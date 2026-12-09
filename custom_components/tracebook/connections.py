"""Known connections: link a Home Assistant entity to a mode or place."""

from __future__ import annotations

import json
import logging
from datetime import date, datetime, time as dt_time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from homeassistant.core import HomeAssistant

from .archive import Archive
from .const import MODE_COLORS

_LOGGER = logging.getLogger(__name__)

#: A connection has to be present for this part of a trip or visit.
MIN_OVERLAP = 0.5


def _matches(state: Any, rule: dict[str, Any]) -> bool:
    """Return True when the state matches the rule."""
    attribute = str(rule.get("attribute") or "").strip()
    try:
        value = state.attributes.get(attribute) if attribute else state.state
    except AttributeError:
        return False
    if value is None:
        return False
    if isinstance(value, str):
        text = value
    else:
        try:
            text = json.dumps(value, ensure_ascii=False, default=str)
        except (TypeError, ValueError):
            text = str(value)
    match = str(rule.get("match") or "").strip().lower()
    if not match:
        return True
    if not attribute:
        # A state is one value; "home" must not match "not_home".
        return text.strip().lower() == match
    return match in text.lower()


def _overlap_ratio(
    begin: datetime,
    end: datetime,
    intervals: list[tuple[datetime, datetime]],
) -> float:
    total = (end - begin).total_seconds()
    if total <= 0:
        return 0.0
    overlap = 0.0
    for interval_begin, interval_end in intervals:
        start = max(begin, interval_begin)
        finish = min(end, interval_end)
        if finish > start:
            overlap += (finish - start).total_seconds()
    return overlap / total


def _entry_span(entry: dict[str, Any]) -> tuple[datetime, datetime] | None:
    try:
        begin = datetime.fromisoformat(str(entry.get("start")))
        end = datetime.fromisoformat(str(entry.get("end")))
    except (TypeError, ValueError):
        return None
    if end <= begin:
        return None
    return begin, end


async def _rule_intervals(
    hass: HomeAssistant,
    rule: dict[str, Any],
    start: datetime,
    end: datetime,
) -> list[tuple[datetime, datetime]]:
    entity_id = str(rule.get("entity_id") or "").strip()
    if not entity_id:
        return []
    try:
        from homeassistant.components.recorder.history import (
            get_significant_states,
        )
    except ImportError:
        return []
    try:
        states_by_entity = await hass.async_add_executor_job(
            lambda: get_significant_states(
                hass,
                start,
                end,
                [entity_id],
                significant_changes_only=False,
            )
        )
    except Exception:  # noqa: BLE001
        _LOGGER.exception(
            "Verbinding %s lezen mislukt", rule.get("name") or entity_id
        )
        return []
    states = (states_by_entity or {}).get(entity_id) or []
    intervals: list[tuple[datetime, datetime]] = []
    for index, state in enumerate(states):
        try:
            begin = state.last_changed
        except AttributeError:
            continue
        if begin < start:
            begin = start
        if index + 1 < len(states):
            try:
                finish = states[index + 1].last_changed
            except AttributeError:
                finish = end
            if finish > end:
                finish = end
        else:
            finish = end
        if finish <= begin:
            continue
        if _matches(state, rule):
            intervals.append((begin, finish))
    return intervals


def _recompute_modes(payload: dict[str, Any]) -> None:
    totals: dict[str, float] = {}
    for entry in payload.get("entries") or []:
        if entry.get("type") != "journey":
            continue
        mode = str(entry.get("mode") or "unknown")
        try:
            distance = float(entry.get("distance") or 0.0)
        except (TypeError, ValueError):
            distance = 0.0
        totals[mode] = totals.get(mode, 0.0) + distance
    summary = payload.get("summary") or {}
    summary["modes"] = [
        {
            "mode": mode,
            "distance": round(distance, 1),
            "color": MODE_COLORS.get(mode, MODE_COLORS["unknown"]),
        }
        for mode, distance in sorted(
            totals.items(), key=lambda item: item[1], reverse=True
        )
    ]
    payload["summary"] = summary


async def apply_connection_rules(
    hass: HomeAssistant,
    archive: Archive,
    entity_id: str,
    day_str: str,
    payload: dict[str, Any],
) -> None:
    """Apply the configured connections to a freshly built day."""
    del entity_id  # Rules apply to the day being viewed.
    raw = await archive.async_meta("connection_rules")
    if not raw:
        return
    try:
        rules = json.loads(raw)
    except (TypeError, ValueError):
        return
    if not isinstance(rules, list) or not rules:
        return
    try:
        day = date.fromisoformat(day_str)
    except ValueError:
        return
    tz = ZoneInfo(hass.config.time_zone)
    start = datetime.combine(day, dt_time.min, tzinfo=tz)
    end = start + timedelta(days=1) - timedelta(seconds=1)

    mode_changed = False
    for rule in rules:
        if not isinstance(rule, dict):
            continue
        target_type = (
            "place" if rule.get("target_type") == "place" else "mode"
        )
        target = str(rule.get("target") or "").strip()
        if not target:
            continue
        intervals = await _rule_intervals(hass, rule, start, end)
        if not intervals:
            continue
        for entry in payload.get("entries") or []:
            if target_type == "mode" and entry.get("type") != "journey":
                continue
            if target_type == "place" and entry.get("type") != "visit":
                continue
            span = _entry_span(entry)
            if span is None:
                continue
            if _overlap_ratio(span[0], span[1], intervals) < MIN_OVERLAP:
                continue
            if target_type == "mode":
                if entry.get("mode") == target:
                    continue
                entry["mode"] = target
                entry["color"] = MODE_COLORS.get(
                    target, MODE_COLORS["unknown"]
                )
                track_ids = set(
                    entry.get("track_ids") or [entry.get("track_id")]
                )
                for route in payload.get("routes") or []:
                    if route.get("track_id") in track_ids:
                        route["mode"] = target
                        route["color"] = entry["color"]
                mode_changed = True
            else:
                entry["name"] = target
                entry["place_name"] = target
    if mode_changed:
        _recompute_modes(payload)
