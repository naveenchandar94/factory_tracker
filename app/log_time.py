from __future__ import annotations

import json
from datetime import datetime
from typing import Any

from app.config import TIMEZONE


def parse_dt(value: str | None) -> datetime | None:
    text = (value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.tzinfo.utcoffset(parsed) is None:
        return parsed.replace(tzinfo=TIMEZONE)
    return parsed.astimezone(TIMEZONE)


def load_time_segments(serialized: str | None, start_time: str | None = None, end_time: str | None = None) -> list[dict[str, datetime]]:
    segments: list[dict[str, datetime]] = []

    raw_text = (serialized or "").strip()
    if raw_text:
        try:
            raw_segments = json.loads(raw_text)
        except json.JSONDecodeError:
            raw_segments = []
        if isinstance(raw_segments, list):
            for item in raw_segments:
                if not isinstance(item, dict):
                    continue
                start_dt = parse_dt(str(item.get("start", "")))
                end_dt = parse_dt(str(item.get("end", "")))
                if start_dt is None or end_dt is None or end_dt < start_dt:
                    continue
                segments.append({"start": start_dt, "end": end_dt})

    if segments:
        segments.sort(key=lambda item: item["start"])
        return segments

    start_dt = parse_dt(start_time)
    end_dt = parse_dt(end_time)
    if start_dt is not None and end_dt is not None and end_dt >= start_dt:
        return [{"start": start_dt, "end": end_dt}]
    return []


def dump_time_segments(segments: list[dict[str, datetime]]) -> str:
    payload = [
        {
            "start": item["start"].astimezone(TIMEZONE).isoformat(),
            "end": item["end"].astimezone(TIMEZONE).isoformat(),
        }
        for item in sorted(segments, key=lambda value: value["start"])
    ]
    return json.dumps(payload, separators=(",", ":"))


def total_segment_seconds(segments: list[dict[str, datetime]]) -> float:
    total = 0.0
    for item in segments:
        start_dt = item.get("start")
        end_dt = item.get("end")
        if start_dt is None or end_dt is None or end_dt < start_dt:
            continue
        total += (end_dt - start_dt).total_seconds()
    return total


def total_segment_minutes(segments: list[dict[str, datetime]], operator_count: int = 1) -> float:
    return (total_segment_seconds(segments) / 60.0) * max(1, operator_count)


def first_segment_start(segments: list[dict[str, datetime]]) -> datetime | None:
    return segments[0]["start"] if segments else None


def last_segment_end(segments: list[dict[str, datetime]]) -> datetime | None:
    return segments[-1]["end"] if segments else None


def format_segments_for_form(segments: list[dict[str, datetime]]) -> list[dict[str, str]]:
    formatted: list[dict[str, str]] = []
    for item in segments:
        formatted.append(
            {
                "start_time": item["start"].astimezone(TIMEZONE).strftime("%Y-%m-%dT%H:%M"),
                "end_time": item["end"].astimezone(TIMEZONE).strftime("%Y-%m-%dT%H:%M"),
            }
        )
    return formatted


def format_segments_for_display(segments: list[dict[str, datetime]]) -> str:
    parts: list[str] = []
    for item in segments:
        parts.append(
            f"{item['start'].astimezone(TIMEZONE).strftime('%Y-%m-%d %H:%M')} to {item['end'].astimezone(TIMEZONE).strftime('%Y-%m-%d %H:%M')}"
        )
    return " | ".join(parts)
