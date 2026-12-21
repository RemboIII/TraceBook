"""Build timeline days from the local archive instead of the recorder.

The heavy lifting (zones, GPS stays, journeys, mode estimation) already exists
in :mod:`ha_history`.  This module feeds it archive points, gives every visit
and journey a stable key, and keeps user edits in locked day snapshots.
"""

from __future__ import annotations

import logging
import statistics
from datetime import date, datetime, time as dt_time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from homeassistant.core import HomeAssistant

from .archive import Archive, stable_key
from .connections import apply_connection_rules
from .geo import _distance_m
from .const import MODE_COLORS
from .ha_history import (
    Point,
    _async_apply_geocoding,
    _build_day,
    _zone_lookup,
)

_LOGGER = logging.getLogger(__name__)

POI_RADIUS_M = 75

#: A tracker that reports at least every 45 seconds gives us enough fixes to
#: recognise stationary GPS drift.  Sparse trackers must keep every fix.
DENSE_STREAM_MAX_INTERVAL_S = 45
DRIFT_ACCURACY_M = 15
DRIFT_MAX_SPEED_MPS = 0.5


def _point_state(latitude: float, longitude: float, zones) -> str:
    """Return the zone name for a coordinate, or an empty string."""
    for zone in zones.values():
        if zone.latitude is None or zone.longitude is None:
            continue
        if _distance_m((latitude, longitude), (zone.latitude, zone.longitude)) <= zone.radius:
            return zone.name
    return ""


def _archive_places(places: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Adapt archive places to the shape ha_history expects."""
    result = []
    for place in places:
        result.append(
            {
                "id": place.get("id"),
                "name": place.get("name"),
                "latitude": place.get("lat"),
                "longitude": place.get("lon"),
            }
        )
    return result


def _rekey_day(
    hass: HomeAssistant,
    entity_id: str,
    day_payload: dict[str, Any],
) -> None:
    """Give entries deterministic keys and mark them editable."""
    zones = _zone_lookup(hass)
    routes_by_track: dict[str, dict[str, Any]] = {}
    for route in day_payload.get("routes") or []:
        track = route.get("track_id")
        if track is not None:
            routes_by_track[str(track)] = route

    for entry in day_payload.get("entries") or []:
        if entry.get("type") == "visit":
            start = str(entry.get("start") or "")
            key = stable_key(
                "local-visit-",
                entity_id,
                start,
                f"{float(entry.get('latitude') or 0):.5f}",
                f"{float(entry.get('longitude') or 0):.5f}",
            )
            entry["key"] = key
            entry["visit_id"] = key
            entry["editable"] = True
            entry["editable_name"] = entry.get("name") or ""
            entry.setdefault("suggested_places", [])
            entry.setdefault("place_id", None)
            entry.setdefault("status", "confirmed")
        elif entry.get("type") == "journey":
            start = str(entry.get("start") or "")
            end = str(entry.get("end") or "")
            key = stable_key("local-journey-", entity_id, start, end)
            old_track_ids = [str(item) for item in (entry.get("track_ids") or [])]
            entry["track_id"] = key
            entry["track_ids"] = [key]
            entry["key"] = key
            entry["editable"] = True
            for old in old_track_ids:
                route = routes_by_track.get(old)
                if route is not None:
                    route["track_id"] = key
            if entry.get("mode") not in MODE_COLORS:
                entry["mode"] = "unknown"
            entry["color"] = MODE_COLORS.get(
                entry["mode"], MODE_COLORS["unknown"]
            )
            for route in day_payload.get("routes") or []:
                if route.get("track_id") == key and route.get("mode") not in MODE_COLORS:
                    route["mode"] = entry["mode"]


def _recompute_summary(payload: dict[str, Any]) -> None:
    entries = payload.get("entries") or []
    journeys = [entry for entry in entries if entry.get("type") == "journey"]
    visits = [entry for entry in entries if entry.get("type") == "visit"]

    mode_totals: dict[str, float] = {}
    distance = 0.0
    moving_seconds = 0.0
    for journey in journeys:
        mode = journey.get("mode") or "unknown"
        value = float(journey.get("distance") or 0)
        distance += value
        moving_seconds += float(journey.get("duration_seconds") or 0)
        if mode not in ("stationary", "unknown", "mixed"):
            mode_totals[mode] = mode_totals.get(mode, 0.0) + value

    stationary_minutes = 0
    for visit in visits:
        stationary_minutes += int(visit.get("duration_minutes") or 0)

    payload["summary"] = {
        "distance": round(distance, 1),
        "unit": "km",
        "places": len({visit.get("name") for visit in visits if visit.get("name")}),
        "moving_minutes": int(round(moving_seconds / 60)),
        "stationary_minutes": stationary_minutes,
        "suggested": 0,
        "confirmed": len(visits),
        "modes": [
            {
                "mode": mode,
                "distance": round(value, 1),
                "color": MODE_COLORS.get(mode, MODE_COLORS["unknown"]),
            }
            for mode, value in sorted(
                mode_totals.items(), key=lambda item: item[1], reverse=True
            )
            if value > 0
        ],
    }


async def _index_visits(archive: Archive, payload: dict[str, Any]) -> None:
    rows: list[dict[str, Any]] = []
    for entry in payload.get("entries") or []:
        if entry.get("type") != "visit":
            continue
        name = str(entry.get("name") or "").strip()
        if not name or name in ("Locatie", "Thuis"):
            continue
        latitude = entry.get("latitude")
        longitude = entry.get("longitude")
        if latitude is None or longitude is None:
            continue
        rows.append(
            {
                "id": f"visit:{entry.get('key')}",
                "name": name,
                "lat": latitude,
                "lon": longitude,
                "address": entry.get("subtitle") or "",
                "source": "visit",
            }
        )
    if rows:
        await archive.async_upsert_place_index(rows)


async def build_local_day(
    hass: HomeAssistant,
    archive: Archive,
    entity_id: str,
    day_str: str,
) -> dict[str, Any]:
    """Derive a fresh (unlocked) day from archived points."""
    tz = ZoneInfo(hass.config.time_zone)
    day = date.fromisoformat(day_str)
    start = datetime.combine(day, dt_time.min, tzinfo=tz)
    end = start + timedelta(days=1) - timedelta(seconds=1)

    rows = await archive.async_points(entity_id, start.timestamp(), end.timestamp())
    zones = _zone_lookup(hass)
    timestamps = [float(row["ts"]) for row in rows]
    intervals = [
        second - first
        for first, second in zip(timestamps, timestamps[1:])
        if second > first
    ]
    dense_stream = (
        bool(intervals)
        and statistics.median(intervals) <= DENSE_STREAM_MAX_INTERVAL_S
    )
    points = []
    for row in rows:
        accuracy: float | None
        try:
            accuracy = (
                float(row["accuracy"])
                if row.get("accuracy") is not None
                else None
            )
        except (TypeError, ValueError):
            accuracy = None
        if accuracy is not None and accuracy > 150:
            # A 150 m+ fix adds jitter to short walks without adding useful
            # detail.
            continue
        speed: float | None
        try:
            speed = (
                float(row["speed"])
                if row.get("speed") is not None
                else None
            )
        except (TypeError, ValueError):
            speed = None
        latitude = float(row["lat"])
        longitude = float(row["lon"])
        state = _point_state(latitude, longitude, zones)
        if (
            dense_stream
            and not state
            and accuracy is not None
            and accuracy > DRIFT_ACCURACY_M
            and speed is not None
            and speed <= DRIFT_MAX_SPEED_MPS
        ):
            # A dense tracker can alternate good GPS fixes with stationary
            # low-accuracy positions hundreds of metres away (fused/network
            # drift while the phone lies still).  Outside a known zone such a
            # fix is noise, not a trip.  Zone fixes are kept so visits stay
            # anchored, and sparse trackers keep every point.
            continue
        points.append(
            Point(
                time=datetime.fromtimestamp(row["ts"], tz),
                latitude=latitude,
                longitude=longitude,
                state=state,
                speed=speed,
            )
        )

    places = _archive_places(await archive.async_places(limit=500))
    rail_clues = None
    if points:
        margin = 0.01
        rail_clues = await archive.async_rail_clues(
            min(point.latitude for point in points) - margin,
            max(point.latitude for point in points) + margin,
            min(point.longitude for point in points) - margin,
            max(point.longitude for point in points) + margin,
        )
    payload = _build_day(
        hass, entity_id, day, points, places, tz, rail_clues
    )
    _rekey_day(hass, entity_id, payload)
    if bool((hass.data.get("tracebook") or {}).get("geocode", True)):
        await _async_apply_geocoding(hass, payload)
    await apply_connection_rules(hass, archive, entity_id, day_str, payload)
    await _index_visits(archive, payload)
    return payload


#: Journeys are re-detected on every build; their start time can drift a
#: little while points are still arriving.  Treat them as the same journey
#: when the starts are within this many seconds.
_JOURNEY_MATCH_SECONDS = 180


def _entry_start_end(
    entry: dict[str, Any],
) -> tuple[datetime | None, datetime | None]:
    """Return the start and end of an entry as datetimes."""
    try:
        start = datetime.fromisoformat(str(entry.get("start")))
    except (TypeError, ValueError):
        start = None
    try:
        end = datetime.fromisoformat(str(entry.get("end")))
    except (TypeError, ValueError):
        end = start
    return start, end


def _overlaps(
    left: dict[str, Any],
    right: dict[str, Any],
) -> bool:
    left_start, left_end = _entry_start_end(left)
    right_start, right_end = _entry_start_end(right)
    if left_start is None or right_start is None:
        return False
    if left_end is None:
        left_end = left_start
    if right_end is None:
        right_end = right_start
    return left_start < right_end and left_end > right_start


def _merge_bounds(
    old: list[list[float]] | None,
    fresh: list[list[float]] | None,
) -> list[list[float]] | None:
    points = [point for point in (old or []) + (fresh or []) if len(point) == 2]
    if not points:
        return old or fresh
    return [
        [min(point[0] for point in points), min(point[1] for point in points)],
        [max(point[0] for point in points), max(point[1] for point in points)],
    ]


def _routes_for_entry(
    payload: dict[str, Any],
    entry: dict[str, Any] | None,
) -> list[dict[str, Any]]:
    """Return every route that belongs to an entry.

    Local days use the journey key as route ``track_id``; days built from HA
    history use a separate HA track id.  Match on all identifiers so an edit
    can never leave an old route behind.
    """
    if not entry:
        return []
    ids = {str(entry.get("key"))}
    if entry.get("track_id") is not None:
        ids.add(str(entry["track_id"]))
    for track_id in entry.get("track_ids") or []:
        ids.add(str(track_id))
    for route_key in entry.get("route_keys") or []:
        ids.add(str(route_key))
    entry_start, entry_end = _entry_start_end(entry)
    result = []
    seen: set[int] = set()
    for route in payload.get("routes") or []:
        if (
            str(route.get("track_id")) in ids
            or str(route.get("key")) in ids
            or str(route.get("entry_key")) in ids
        ):
            seen.add(id(route))
            result.append(route)
            continue
        if (
            entry.get("type") != "journey"
            or entry_start is None
            or entry_end is None
        ):
            continue
        # Older merged journeys could be missing a route id.  Every route
        # that lies inside the journey's time span belongs to that trip.
        route_start = _parse_moment(route.get("start"))
        route_end = _parse_moment(route.get("end"))
        if route_start is None or route_end is None:
            continue
        if (
            route_start >= entry_start - timedelta(seconds=1)
            and route_end <= entry_end + timedelta(seconds=1)
        ):
            seen.add(id(route))
            result.append(route)
    return result


def _set_route_mode(
    route: dict[str, Any],
    mode: str,
    color: str,
) -> None:
    route["mode"] = mode
    route["color"] = color
    for segment in route.get("segments") or []:
        if isinstance(segment, dict):
            segment["mode"] = mode
            segment["color"] = color


def _route_for(payload: dict[str, Any], key: str) -> dict[str, Any] | None:
    entry = _find(payload, key)
    routes = _routes_for_entry(payload, entry)
    if routes:
        return routes[0]
    for route in payload.get("routes") or []:
        if str(route.get("track_id")) == key:
            return route
    return None


def _match_locked(
    entry: dict[str, Any],
    locked: list[dict[str, Any]],
    used: set[int] | None = None,
) -> dict[str, Any] | None:
    """Find the unused locked entry that belongs to a freshly built entry."""
    used = used or set()
    key = str(entry.get("key"))
    for candidate in locked:
        if id(candidate) in used:
            continue
        if candidate.get("type") != entry.get("type"):
            continue
        if str(candidate.get("key")) == key:
            return candidate
    if entry.get("type") != "journey":
        return None
    start, _ = _entry_start_end(entry)
    if start is None:
        return None
    best: dict[str, Any] | None = None
    best_delta: float | None = None
    for candidate in locked:
        if id(candidate) in used:
            continue
        if candidate.get("type") != "journey":
            continue
        other, _ = _entry_start_end(candidate)
        if other is None:
            continue
        delta = abs((other - start).total_seconds())
        if delta <= _JOURNEY_MATCH_SECONDS and (
            best_delta is None or delta < best_delta
        ):
            best = candidate
            best_delta = delta
    return best


def _merge_locked_snapshot(
    old: dict[str, Any],
    fresh: dict[str, Any],
) -> dict[str, Any]:
    """Grow a locked day with newly arrived archive points.

    Locking a day used to freeze it completely: an edit early in the day hid
    every registration that arrived later.  A locked snapshot only has to
    protect the user's changes, not stop the day from growing.  New entries
    (later in the day or imported late) are appended and existing entries get
    their dynamic values updated, while names, notes and manual merges from
    the snapshot win.
    """
    if not old.get("entries"):
        return fresh

    entries = [dict(entry) for entry in old["entries"]]
    routes = [dict(route) for route in old.get("routes") or []]
    routes_by_key = {
        str(route.get("track_id")): route for route in routes
    }
    deleted = {str(key) for key in old.get("deleted_keys") or []}
    deleted_journeys = [
        item
        for item in old.get("deleted_journeys") or []
        if isinstance(item, dict)
    ]
    merged_from = {
        str(key)
        for entry in entries
        for key in entry.get("merged_from") or []
    }

    def _is_deleted_journey(entry: dict[str, Any]) -> bool:
        if entry.get("type") != "journey":
            return False
        start, end = _entry_start_end(entry)
        if start is None:
            return False
        for item in deleted_journeys:
            removed_start = _parse_moment(item.get("start"))
            removed_end = _parse_moment(item.get("end"))
            if removed_start is None:
                continue
            if (
                abs((start - removed_start).total_seconds())
                <= _JOURNEY_MATCH_SECONDS
            ):
                return True
            if removed_end is not None and end is not None:
                overlap = (
                    min(end, removed_end) - max(start, removed_start)
                ).total_seconds()
                if overlap > 0:
                    shorter = max(
                        1.0,
                        min(
                            (end - start).total_seconds(),
                            (removed_end - removed_start).total_seconds(),
                        ),
                    )
                    if overlap / shorter >= 0.5:
                        return True
        return False

    changed = False
    matched_ids: set[int] = set()
    dynamic_fields = (
        "start",
        "end",
        "duration_minutes",
        "duration_seconds",
        "distance",
        "end_latitude",
        "end_longitude",
        "end_state",
        "address",
        "subtitle",
        "speed_max",
        "mode",
        "color",
    )

    for entry in fresh.get("entries") or []:
        key = str(entry.get("key"))
        if key in deleted or key in merged_from or _is_deleted_journey(entry):
            # The user removed or merged this entry; do not resurrect it.
            changed = True
            continue

        match = _match_locked(entry, entries, matched_ids)
        if match is not None:
            matched_ids.add(id(match))
            if match.get("user_merged") or match.get("merged"):
                # A manual merge owns this time span until the user resets
                # the day; do not split it up again.
                continue
            old_start, old_end = _entry_start_end(match)
            new_start, new_end = _entry_start_end(entry)
            for field in dynamic_fields:
                if field not in entry:
                    continue
                if field in ("mode", "color") and match.get("user_edited"):
                    continue
                if (
                    field in ("end", "duration_minutes", "duration_seconds")
                    and old_end is not None
                    and new_end is not None
                    and new_end < old_end
                    and match.get("type") == "visit"
                ):
                    # Never shrink a visit that the user merged by hand.
                    continue
                if match.get(field) != entry.get(field):
                    match[field] = entry[field]
                    changed = True
            if entry.get("type") == "journey":
                fresh_route = _route_for(fresh, key)
                if fresh_route is not None:
                    route = dict(fresh_route)
                    # Rebuilding a day redetects the route with its original
                    # mode.  Without this the entry keeps the user's mode
                    # (e.g. driving) while the map falls back to the old
                    # bicycle icon and blue line.
                    if match.get("mode"):
                        _set_route_mode(
                            route,
                            match["mode"],
                            match.get("color") or MODE_COLORS["unknown"],
                        )
                    route["track_id"] = str(match.get("key"))
                    target_key = str(match.get("key"))
                    existing = routes_by_key.get(target_key)
                    if existing is None:
                        routes.append(route)
                        routes_by_key[target_key] = route
                    elif existing != route:
                        index = routes.index(existing)
                        routes[index] = route
                        routes_by_key[target_key] = route
                    changed = True
            continue

        # A brand-new entry.  Append it when it lies after everything the
        # snapshot already covers, or when it fills a gap that no locked
        # entry covers (late-imported points).
        start, _ = _entry_start_end(entry)
        covered_ends = [
            end for end in (_entry_start_end(item)[1] for item in entries)
            if end is not None
        ]
        covered_end = max(covered_ends) if covered_ends else None
        in_gap = not any(_overlaps(entry, item) for item in entries)
        after_end = (
            start is not None
            and covered_end is not None
            and start >= covered_end - timedelta(seconds=30)
        )
        if in_gap or after_end:
            entries.append(dict(entry))
            route = _route_for(fresh, key)
            if route is not None:
                routes.append(dict(route))
                routes_by_key[key] = routes[-1]
            changed = True

    if not changed:
        return old

    payload = dict(old)
    payload["entries"] = sorted(
        entries, key=lambda item: str(item.get("start") or "")
    )
    payload["routes"] = routes
    payload["bounds"] = _merge_bounds(old.get("bounds"), fresh.get("bounds"))
    if old.get("deleted_keys"):
        payload["deleted_keys"] = old["deleted_keys"]
    if old.get("deleted_journeys"):
        payload["deleted_journeys"] = old["deleted_journeys"]
    _recompute_summary(payload)
    return payload


async def get_local_day(
    hass: HomeAssistant,
    archive: Archive,
    entity_id: str,
    day_str: str,
) -> dict[str, Any]:
    """Return a day, keeping user edits while new archive points come in."""
    snapshot = await archive.async_snapshot(entity_id, day_str)
    if snapshot and snapshot.get("locked"):
        # Rebuild from the archive and re-apply the locked snapshot so a day
        # that was edited early keeps growing during the rest of the day.
        fresh = await build_local_day(hass, archive, entity_id, day_str)
        merged = _merge_locked_snapshot(snapshot["payload"], fresh)
        if merged is not snapshot["payload"] and merged != snapshot["payload"]:
            await archive.async_save_snapshot(
                entity_id, day_str, merged, locked=True
            )
        await _index_visits(archive, merged)
        return merged
    return await build_local_day(hass, archive, entity_id, day_str)


async def lock_day(
    hass: HomeAssistant,
    archive: Archive,
    entity_id: str,
    day_str: str,
) -> dict[str, Any]:
    """Freeze a freshly derived day so later edits keep stable IDs."""
    payload = await build_local_day(hass, archive, entity_id, day_str)
    await archive.async_save_snapshot(entity_id, day_str, payload, locked=True)
    return payload


async def get_local_month(
    hass: HomeAssistant,
    archive: Archive,
    entity_id: str,
    year: int,
    month: int,
) -> dict[str, Any]:
    tz = ZoneInfo(hass.config.time_zone)
    first = date(year, month, 1)
    last = (
        date(year + 1, 1, 1)
        if month == 12
        else date(year, month + 1, 1)
    ) - timedelta(days=1)
    start = datetime.combine(first, dt_time.min, tzinfo=tz)
    end = datetime.combine(last, dt_time.min, tzinfo=tz) + timedelta(
        days=1
    ) - timedelta(seconds=1)
    counts = await archive.async_days(
        entity_id, start.timestamp(), end.timestamp()
    )
    return {
        "year": year,
        "month": month,
        "days": {day: {"points": count} for day, count in counts.items()},
    }


# ----------------------------------------------------------------------
# Snapshot mutations
# ----------------------------------------------------------------------
def _find(payload: dict[str, Any], key: str) -> dict[str, Any] | None:
    for entry in payload.get("entries") or []:
        if entry.get("key") == key:
            return entry
    return None


def _remove(payload: dict[str, Any], key: str) -> None:
    entry = _find(payload, key)
    routes = _routes_for_entry(payload, entry)
    payload["entries"] = [
        entry for entry in payload.get("entries") or [] if entry.get("key") != key
    ]
    if routes:
        doomed = {id(route) for route in routes}
        payload["routes"] = [
            route
            for route in payload.get("routes") or []
            if id(route) not in doomed
        ]
        return
    payload["routes"] = [
        route for route in payload.get("routes") or [] if str(route.get("track_id")) != key
    ]


def update_visit(
    payload: dict[str, Any],
    key: str,
    updates: dict[str, Any],
) -> dict[str, Any] | None:
    entry = _find(payload, key)
    if entry is None or entry.get("type") != "visit":
        return None
    if "name" in updates:
        name = str(updates["name"]).strip()
        if name and not entry.get("is_home"):
            entry["name"] = name
            entry["place_name"] = name
            entry["subtitle"] = ""
    if "place_id" in updates:
        entry["place_id"] = updates["place_id"]
    if "note" in updates:
        entry["note"] = updates["note"]
    if "status" in updates:
        entry["status"] = updates["status"]
    entry["user_edited"] = True
    _recompute_summary(payload)
    return entry


def delete_visit(payload: dict[str, Any], key: str) -> bool:
    entry = _find(payload, key)
    if entry is None or entry.get("type") != "visit":
        return False
    _remove(payload, key)
    # Remember the removal: the visit will be detected again when the day is
    # rebuilt from the archive and must not reappear.
    deleted = payload.setdefault("deleted_keys", [])
    if key not in deleted:
        deleted.append(key)
    _recompute_summary(payload)
    return True


def delete_journey(payload: dict[str, Any], key: str) -> bool:
    entry = _find(payload, key)
    if entry is None or entry.get("type") != "journey":
        return False
    start = entry.get("start")
    end = entry.get("end")
    _remove(payload, key)
    # Remember the removal: a journey is detected again when the day is
    # rebuilt, and its key can shift slightly when the start or end moves.
    deleted = payload.setdefault("deleted_keys", [])
    if key not in deleted:
        deleted.append(key)
    deleted_journeys = payload.setdefault("deleted_journeys", [])
    deleted_journeys.append(
        {"key": str(key), "start": start, "end": end}
    )
    _recompute_summary(payload)
    return True


def merge_visits(payload: dict[str, Any], keys: list[str]) -> dict[str, Any] | None:
    selected = [
        entry
        for entry in payload.get("entries") or []
        if entry.get("key") in keys and entry.get("type") == "visit"
    ]
    if len(selected) < 2:
        return None
    selected.sort(key=lambda item: item.get("start") or "")
    entries = sorted(
        payload.get("entries") or [],
        key=lambda item: str(item.get("start") or ""),
    )
    positions = {
        str(entry.get("key")): index for index, entry in enumerate(entries)
    }
    selected_keys = [str(item.get("key")) for item in selected]
    if any(key not in positions for key in selected_keys):
        return None
    first_index = min(positions[key] for key in selected_keys)
    last_index = max(positions[key] for key in selected_keys)
    span = entries[first_index : last_index + 1]
    first = entries[first_index]
    last = entries[last_index]
    durations = [max(1, int(item.get("duration_minutes") or 1)) for item in selected]
    total = sum(durations)
    first["start"] = first.get("start")
    first["end"] = last.get("end")
    first["latitude"] = sum(
        float(item.get("latitude") or 0) * weight
        for item, weight in zip(selected, durations, strict=False)
    ) / total
    first["longitude"] = sum(
        float(item.get("longitude") or 0) * weight
        for item, weight in zip(selected, durations, strict=False)
    ) / total
    try:
        begin = datetime.fromisoformat(first["start"])
        finish = datetime.fromisoformat(first["end"])
        first["duration_minutes"] = int((finish - begin).total_seconds() / 60)
    except (KeyError, TypeError, ValueError):
        first["duration_minutes"] = total
    first["user_merged"] = True
    notes = [
        str(item.get("note")).strip()
        for item in selected
        if str(item.get("note") or "").strip()
    ]
    if notes:
        first["note"] = " ".join(dict.fromkeys(notes))
        first["user_edited"] = True
    # Everything between the first and last selected visit becomes part of
    # the merged visit: other visits and the tiny trips between them.
    first_key = str(first.get("key"))
    merged_from = [str(entry.get("key")) for entry in span]
    first["merged_from"] = merged_from
    for entry in span:
        entry_key = str(entry.get("key"))
        if entry_key != first_key:
            _remove(payload, entry_key)
    _recompute_summary(payload)
    return first


def update_journey(
    payload: dict[str, Any],
    key: str,
    mode: str | None = None,
    note: str | None = None,
) -> dict[str, Any] | None:
    entry = _find(payload, key)
    if entry is None or entry.get("type") != "journey":
        return None
    routes = _routes_for_entry(payload, entry)
    # Heal older merged trips whose track_ids were incomplete so the map can
    # select and recolour every part of the trip.
    track_ids = entry.setdefault("track_ids", [])
    if entry.get("track_id") is not None and str(entry["track_id"]) not in track_ids:
        track_ids.append(str(entry["track_id"]))
    for route in routes:
        for identifier in (route.get("track_id"), route.get("key")):
            if identifier is not None and str(identifier) not in track_ids:
                track_ids.append(str(identifier))
    if mode:
        entry["mode"] = mode
        entry["color"] = MODE_COLORS.get(mode, MODE_COLORS["unknown"])
        for route in routes:
            _set_route_mode(route, entry["mode"], entry["color"])
    if note is not None:
        entry["note"] = note
    entry["user_edited"] = True
    _recompute_summary(payload)
    return entry


def merge_journeys(payload: dict[str, Any], keys: list[str]) -> dict[str, Any] | None:
    selected = [
        entry
        for entry in payload.get("entries") or []
        if entry.get("key") in keys and entry.get("type") == "journey"
    ]
    if len(selected) < 2:
        return None
    selected.sort(key=lambda item: item.get("start") or "")
    first = selected[0]
    last = selected[-1]
    distance = sum(float(item.get("distance") or 0) for item in selected)
    duration = sum(float(item.get("duration_seconds") or 0) for item in selected)
    first["end"] = last.get("end")
    first["distance"] = round(distance, 1)
    first["duration_seconds"] = int(duration)
    first["merged"] = True
    first["user_merged"] = True
    first["merged_from"] = [str(item.get("key")) for item in selected]
    # Keep every route of every part and let the card link them to the merged
    # journey through its track ids.
    first["track_ids"] = []
    for item in selected:
        identifiers = [
            item.get("key"),
            item.get("track_id"),
            *(item.get("track_ids") or []),
        ]
        for route in _routes_for_entry(payload, item):
            identifiers.extend(
                [route.get("track_id"), route.get("key")]
            )
        for identifier in identifiers:
            if identifier is not None and str(identifier) not in first["track_ids"]:
                first["track_ids"].append(str(identifier))
    first["note"] = " ".join(
        str(item.get("note")) for item in selected if item.get("note")
    ).strip()
    # Keep the routes of every part; the card links them to the merged
    # journey through its track ids.
    for item in selected[1:]:
        _remove_entry(payload, item["key"])
    _recompute_summary(payload)
    return first




def _parse_moment(value: Any) -> datetime | None:
    try:
        return datetime.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None


def _path_distance_km(coordinates: list[Any]) -> float:
    total = 0.0
    previous = None
    for coordinate in coordinates:
        if not isinstance(coordinate, (list, tuple)) or len(coordinate) < 2:
            continue
        point = (float(coordinate[0]), float(coordinate[1]))
        if previous is not None:
            total += _distance_m(previous, point)
        previous = point
    return total / 1000


def _route_times(route: dict[str, Any]) -> list[str]:
    """Return one ISO timestamp per coordinate, interpolating if needed."""
    coordinates = route.get("coordinates") or []
    times = [str(item) for item in (route.get("times") or [])]
    if len(times) == len(coordinates) and times:
        return times
    start = _parse_moment(route.get("start"))
    end = _parse_moment(route.get("end"))
    if start is None or end is None or len(coordinates) < 2:
        return [""] * len(coordinates)
    step = (end - start) / (len(coordinates) - 1)
    return [(start + step * index).isoformat() for index in range(len(coordinates))]


def _set_route_times(route: dict[str, Any], times: list[str]) -> None:
    route["times"] = times


def _remove_entry(payload: dict[str, Any], key: str) -> None:
    """Remove an entry but keep its routes (used when merging journeys)."""
    payload["entries"] = [
        entry for entry in payload.get("entries") or [] if entry.get("key") != key
    ]


def _remove_visit_with_memory(payload: dict[str, Any], key: str) -> None:
    _remove(payload, key)
    deleted = payload.setdefault("deleted_keys", [])
    if key not in deleted:
        deleted.append(key)


def move_journey_part(
    payload: dict[str, Any],
    key: str,
    split_iso: str,
    direction: str,
    target_key: str | None = None,
) -> dict[str, Any] | None:
    """Move the tail or head of a journey to the adjacent journey.

    ``tail_to_next`` moves everything after ``split_iso`` to the next journey
    in the day; ``head_to_previous`` moves everything before it to the previous
    journey.  Visits between source and target are removed because the moved
    track crosses their time span; the user can rebuild the day to undo this.
    """
    if direction not in ("tail_to_next", "head_to_previous"):
        return None
    source = _find(payload, key)
    if source is None or source.get("type") != "journey":
        return None

    entries = payload.get("entries") or []
    entries.sort(key=lambda item: item.get("start") or "")
    if source not in entries:
        return None
    source_index = entries.index(source)
    tail = direction == "tail_to_next"

    target = _find(payload, target_key) if target_key else None
    if target is not None:
        if target.get("type") != "journey" or target.get("key") == source.get("key"):
            return None
        if target not in entries:
            return None
        target_index = entries.index(target)
        if tail and target_index <= source_index:
            return None
        if not tail and target_index >= source_index:
            return None
        between = entries[
            min(source_index, target_index) + 1 : max(source_index, target_index)
        ]
    else:
        if tail:
            target = next(
                (
                    entry
                    for entry in entries[source_index + 1 :]
                    if entry.get("type") == "journey"
                ),
                None,
            )
            between = (
                entries[source_index + 1 : entries.index(target)]
                if target in entries
                else []
            )
        else:
            target = next(
                (
                    entry
                    for entry in reversed(entries[:source_index])
                    if entry.get("type") == "journey"
                ),
                None,
            )
            between = (
                entries[entries.index(target) + 1 : source_index]
                if target in entries
                else []
            )

    if target is None:
        return None

    route = _route_for(payload, key)
    if route is None:
        return None
    coordinates = list(route.get("coordinates") or [])
    if len(coordinates) < 4:
        return None
    times = _route_times(route)
    split = _parse_moment(split_iso)
    if split is None:
        split = _parse_moment(times[len(times) // 2])
    if split is None:
        return None

    index = len(coordinates) - 1
    for position, stamp in enumerate(times):
        moment = _parse_moment(stamp)
        if moment is not None and moment >= split:
            index = position
            break
    index = max(2, min(index, len(coordinates) - 2))

    if tail:
        keep_coordinates = coordinates[:index]
        keep_times = times[:index]
        moved_coordinates = coordinates[index:]
        moved_times = times[index:]
    else:
        keep_coordinates = coordinates[index:]
        keep_times = times[index:]
        moved_coordinates = coordinates[:index]
        moved_times = times[:index]

    if len(keep_coordinates) < 2 or len(moved_coordinates) < 2:
        return None

    source["start"] = keep_times[0] or source.get("start")
    source["end"] = keep_times[-1] or source.get("end")
    source["distance"] = round(_path_distance_km(keep_coordinates), 1)
    source_begin = _parse_moment(source["start"])
    source_finish = _parse_moment(source["end"])
    if source_begin is not None and source_finish is not None:
        source["duration_seconds"] = max(
            0, int((source_finish - source_begin).total_seconds())
        )
    source["user_edited"] = True
    route["coordinates"] = keep_coordinates
    _set_route_times(route, keep_times)
    route["start"] = source["start"]
    route["end"] = source["end"]
    route["distance"] = source["distance"]
    route["duration_seconds"] = source["duration_seconds"]
    route.pop("segments", None)

    target_route = _route_for(payload, str(target.get("key")))
    if target_route is None:
        target_route = {
            "track_id": target.get("key"),
            "mode": target.get("mode") or "unknown",
            "color": target.get("color") or MODE_COLORS["unknown"],
            "coordinates": [],
            "times": [],
            "distance": float(target.get("distance") or 0),
            "duration_seconds": int(target.get("duration_seconds") or 0),
            "start": target.get("start"),
            "end": target.get("end"),
        }
        payload.setdefault("routes", []).append(target_route)
    target_coordinates = list(target_route.get("coordinates") or [])
    target_times = _route_times(target_route)

    if tail:
        target_coordinates = moved_coordinates + target_coordinates
        target_times = moved_times + target_times
        target["start"] = moved_times[0] or target.get("start")
    else:
        target_coordinates = target_coordinates + moved_coordinates
        target_times = target_times + moved_times
        target["end"] = moved_times[-1] or target.get("end")

    target["distance"] = round(
        float(target.get("distance") or 0)
        + _path_distance_km(moved_coordinates),
        1,
    )
    target_begin = _parse_moment(target["start"])
    target_finish = _parse_moment(target["end"])
    if target_begin is not None and target_finish is not None:
        target["duration_seconds"] = max(
            0, int((target_finish - target_begin).total_seconds())
        )
    target["user_edited"] = True
    target_route["coordinates"] = target_coordinates
    _set_route_times(target_route, target_times)
    target_route["start"] = target["start"]
    target_route["end"] = target["end"]
    target_route["distance"] = target["distance"]
    target_route["duration_seconds"] = target["duration_seconds"]
    target_route["mode"] = target.get("mode") or target_route.get("mode")
    target_route["color"] = target.get("color") or target_route.get("color")
    target_route.pop("segments", None)

    for entry in between:
        entry_key = str(entry.get("key"))
        if entry.get("type") == "visit":
            _remove_visit_with_memory(payload, entry_key)
        else:
            _remove(payload, entry_key)

    _recompute_summary(payload)
    return {"source": source, "target": target}


def reset_day(payload: dict[str, Any]) -> None:
    """Placeholder for a future 'recalculate day' action."""
    _recompute_summary(payload)
