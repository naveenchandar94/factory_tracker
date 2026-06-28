from __future__ import annotations

import csv
import io
from datetime import date, datetime, timedelta
from urllib.parse import quote, urlencode
from typing import Any

from fastapi import FastAPI, Form, HTTPException, Query, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import ValidationError

from app.analytics import (
    aggregate_processing_minutes_by_station,
    aggregate_rejects_rework_by_station,
    count_work_orders_by_status,
    compute_all_stations_metrics,
    compute_bottlenecks,
    iter_operation_logs,
    parse_dt,
    compute_station_detail_tables,
    compute_station_metrics,
    to_int,
)
from app.config import (
    BASE_DIR,
    DEFAULT_STALE_HOURS,
    DEFAULT_WINDOW_HOURS,
    REASON_CODES,
    START_TIME_OFFSET_MINUTES,
    TIMEZONE,
)
from app.init_data import initialize_data_files
from app.log_time import (
    first_segment_start,
    format_segments_for_display,
    format_segments_for_form,
    last_segment_end,
    load_time_segments,
    total_segment_minutes,
    total_segment_seconds,
)
from app.models import OperationLogCreate, WorkOrderCreate
from app.storage import CSVStorage, StorageError

app = FastAPI(title="Manufacturing WO Tracker", version="0.2.0")
templates = Jinja2Templates(directory=str(BASE_DIR / "app" / "templates"))
storage = CSVStorage(data_dir=BASE_DIR / "data")
app.mount("/assets", StaticFiles(directory=str(BASE_DIR / "data")), name="assets")


@app.on_event("startup")
def startup_event() -> None:
    initialize_data_files()


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


def _format_dt_local(value: datetime) -> str:
    return value.astimezone(TIMEZONE).strftime("%Y-%m-%dT%H:%M")


def _now_dubai() -> datetime:
    return datetime.now(TIMEZONE)


def _parse_datetime_input(value: str) -> datetime:
    text = (value or "").strip()
    if not text:
        raise ValueError("Datetime value is required")

    normalized = text.replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise ValueError("Invalid datetime format") from exc

    if parsed.tzinfo is None or parsed.tzinfo.utcoffset(parsed) is None:
        parsed = parsed.replace(tzinfo=TIMEZONE)
    else:
        parsed = parsed.astimezone(TIMEZONE)
    return parsed


def _parse_optional_datetime_input(value: str) -> datetime | None:
    text = (value or "").strip()
    if not text:
        return None
    return _parse_datetime_input(text)


def _format_dt_display(value: datetime | None) -> str:
    if value is None:
        return "N/A"
    return value.astimezone(TIMEZONE).strftime("%Y-%m-%d %H:%M")


def _format_seconds_human(seconds: float | None) -> str:
    if seconds is None:
        return "N/A"
    total = int(max(seconds, 0))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    return f"{hours}h {minutes}m {secs}s"


def _positive_int(value: str | int | None) -> int:
    try:
        parsed = int(value or 1)
    except (TypeError, ValueError):
        return 1
    return max(parsed, 1)


def _safe_parse_datetime(value: str) -> datetime | None:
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


def _errors_by_field(exc: ValidationError) -> dict[str, list[str]]:
    errors: dict[str, list[str]] = {}
    for err in exc.errors():
        loc = err.get("loc", [])
        field = str(loc[-1]) if loc else "__all__"
        errors.setdefault(field, []).append(err.get("msg", "Invalid value"))
    return errors


def _precedence_activities() -> list[str]:
    precedence_file = BASE_DIR / "data" / "Precedence and Suceedance.csv"
    if not precedence_file.exists() or precedence_file.stat().st_size == 0:
        return []

    activities: list[str] = []
    seen: set[str] = set()
    with precedence_file.open("r", newline="", encoding="utf-8") as handle:
        reader = csv.reader(handle)
        for row in reader:
            if not row:
                continue
            name = (row[0] or "").strip()
            if not name:
                continue
            key = name.lower()
            if key in seen:
                continue
            seen.add(key)
            activities.append(name)
    return activities


def _build_form_context(
    request: Request,
    station_id: str,
    values: dict[str, Any],
    errors: dict[str, list[str]] | None = None,
    form_error: str | None = None,
) -> dict[str, Any]:
    stations = storage.get_stations()
    station = next((item for item in stations if item["station_id"] == station_id), None)

    if station is None:
        return {
            "request": request,
            "stations": stations,
            "form_error": f"Unknown station_id '{station_id}'",
        }

    work_orders = storage.get_work_orders(active_only=True)
    activities = storage.get_activities_by_station(station_id)
    operators = storage.get_operators_for_station(station_id)
    precedence_activities = _precedence_activities()

    if values.get("activity_id") == "" and len(activities) == 1:
        values["activity_id"] = activities[0]["activity_id"]

    operator_ids = values.get("operator_ids")
    if not isinstance(operator_ids, list):
        operator_ids = []
    values["operator_ids"] = operator_ids

    return {
        "request": request,
        "station": station,
        "work_orders": work_orders,
        "activities": activities,
        "operators": operators,
        "values": values,
        "errors": errors or {},
        "form_error": form_error,
        "reason_codes": REASON_CODES,
        "precedence_activities": precedence_activities,
    }


def _default_form_values(station_id: str, wo_id: str = "") -> dict[str, Any]:
    now = _now_dubai()
    default_segments = [
        {
            "start_time": _format_dt_local(now - timedelta(minutes=START_TIME_OFFSET_MINUTES)),
            "end_time": _format_dt_local(now),
        }
    ]
    return {
        "supervisor": "",
        "station_id": station_id,
        "wo_id": wo_id,
        "activity_id": "",
        "activity_description": "",
        "activity_description_other": "",
        "operator_id": "",
        "operator_ids": [""],
        "start_time": default_segments[0]["start_time"],
        "end_time": default_segments[0]["end_time"],
        "time_segments": default_segments,
        "qty_good": 0,
        "qty_rework": 0,
        "qty_reject": 0,
        "num_operators": 1,
        "reason_code": "",
        "remarks": "",
        "supervisor_checkin_time": now.isoformat(),
    }


def _operation_log_form_values(row: dict[str, str]) -> dict[str, Any]:
    activity_description = (row.get("activity_description", "") or "").strip()
    precedence_options = set(_precedence_activities())
    activity_description_value = activity_description
    activity_description_other = ""
    if activity_description and activity_description not in precedence_options:
        activity_description_value = "__other__"
        activity_description_other = activity_description

    segments = load_time_segments(
        row.get("time_segments", ""),
        start_time=row.get("start_time", ""),
        end_time=row.get("end_time", ""),
    )
    start_dt = first_segment_start(segments) or _safe_parse_datetime(row.get("start_time", ""))
    end_dt = last_segment_end(segments) or _safe_parse_datetime(row.get("end_time", ""))
    checkin_dt = _safe_parse_datetime(row.get("supervisor_checkin_time", ""))
    operator_ids = [item.strip() for item in (row.get("operator_id", "") or "").split(",") if item.strip()]

    return {
        "supervisor": row.get("supervisor", ""),
        "station_id": row.get("station_id", ""),
        "wo_id": row.get("wo_id", ""),
        "activity_id": row.get("activity_id", ""),
        "activity_description": activity_description_value,
        "activity_description_other": activity_description_other,
        "operator_id": "",
        "operator_ids": operator_ids or [""],
        "start_time": _format_dt_local(start_dt) if start_dt is not None else "",
        "end_time": _format_dt_local(end_dt) if end_dt is not None else "",
        "time_segments": format_segments_for_form(segments) or [
            {
                "start_time": _format_dt_local(start_dt) if start_dt is not None else "",
                "end_time": _format_dt_local(end_dt) if end_dt is not None else "",
            }
        ],
        "qty_good": row.get("qty_good", "0"),
        "qty_rework": row.get("qty_rework", "0"),
        "qty_reject": row.get("qty_reject", "0"),
        "num_operators": row.get("num_operators", str(max(len(operator_ids), 1))),
        "reason_code": row.get("reason_code", ""),
        "remarks": row.get("remarks", ""),
        "supervisor_checkin_time": checkin_dt.isoformat() if checkin_dt is not None else _now_dubai().isoformat(),
    }


def _coerce_log_payload_from_values(values: dict[str, Any]) -> tuple[dict[str, Any], dict[str, list[str]]]:
    errors: dict[str, list[str]] = {}

    def parse_non_negative_int(raw: str, field: str) -> int:
        try:
            parsed = int(raw)
        except (TypeError, ValueError):
            errors.setdefault(field, []).append("Must be an integer")
            return 0
        if parsed < 0:
            errors.setdefault(field, []).append("Must be >= 0")
            return 0
        return parsed

    def parse_positive_int(raw: str, field: str) -> int:
        try:
            parsed = int(raw)
        except (TypeError, ValueError):
            errors.setdefault(field, []).append("Must be an integer")
            return 1
        if parsed < 1:
            errors.setdefault(field, []).append("Must be >= 1")
            return 1
        return parsed

    parsed_start = None
    parsed_end = None
    parsed_checkin = None
    parsed_segments: list[dict[str, datetime]] = []

    raw_segment_starts = values.get("segment_start_times", [])
    raw_segment_ends = values.get("segment_end_times", [])
    if not isinstance(raw_segment_starts, list):
        raw_segment_starts = [raw_segment_starts]
    if not isinstance(raw_segment_ends, list):
        raw_segment_ends = [raw_segment_ends]

    segment_count = max(len(raw_segment_starts), len(raw_segment_ends))
    for index in range(segment_count):
        start_raw = str(raw_segment_starts[index] if index < len(raw_segment_starts) else "").strip()
        end_raw = str(raw_segment_ends[index] if index < len(raw_segment_ends) else "").strip()
        if not start_raw and not end_raw:
            continue
        if not start_raw or not end_raw:
            errors.setdefault("time_segments", []).append(f"Time split {index + 1} must include both start and end")
            continue
        try:
            segment_start = _parse_datetime_input(start_raw)
            segment_end = _parse_datetime_input(end_raw)
        except ValueError as exc:
            errors.setdefault("time_segments", []).append(f"Time split {index + 1}: {exc}")
            continue
        if segment_end < segment_start:
            errors.setdefault("time_segments", []).append(
                f"Time split {index + 1} end must be greater than or equal to start"
            )
            continue
        parsed_segments.append({"start": segment_start, "end": segment_end})

    if not parsed_segments:
        try:
            parsed_start = _parse_datetime_input(values.get("start_time", ""))
        except ValueError as exc:
            errors.setdefault("start_time", []).append(str(exc))

        try:
            parsed_end = _parse_datetime_input(values.get("end_time", ""))
        except ValueError as exc:
            errors.setdefault("end_time", []).append(str(exc))

        if parsed_start is not None and parsed_end is not None and parsed_end >= parsed_start:
            parsed_segments = [{"start": parsed_start, "end": parsed_end}]
    else:
        parsed_segments.sort(key=lambda item: item["start"])
        parsed_start = parsed_segments[0]["start"]
        parsed_end = parsed_segments[-1]["end"]

    try:
        parsed_checkin = _parse_datetime_input(values.get("supervisor_checkin_time", ""))
    except ValueError as exc:
        errors.setdefault("supervisor_checkin_time", []).append(str(exc))

    raw_operator_ids = values.get("operator_ids", [])
    if not isinstance(raw_operator_ids, list):
        raw_operator_ids = []
    operator_ids = [str(item).strip() for item in raw_operator_ids if str(item).strip()]
    legacy_operator_id = str(values.get("operator_id", "")).strip()
    if not operator_ids and legacy_operator_id:
        operator_ids = [legacy_operator_id]

    num_operators = parse_positive_int(values.get("num_operators", "1"), "num_operators")
    if len(operator_ids) != num_operators:
        errors.setdefault("operator_ids", []).append(f"Select exactly {num_operators} operator(s)")
    elif len(set(operator_ids)) != len(operator_ids):
        errors.setdefault("operator_ids", []).append("Each selected operator must be unique")

    payload_data = {
        "supervisor": values.get("supervisor", ""),
        "station_id": values.get("station_id", ""),
        "wo_id": values.get("wo_id", ""),
        "activity_id": values.get("activity_id", ""),
        "operator_id": ", ".join(operator_ids),
        "start_time": parsed_start,
        "end_time": parsed_end,
        "time_segments": parsed_segments,
        "qty_good": parse_non_negative_int(values.get("qty_good", "0"), "qty_good"),
        "qty_rework": parse_non_negative_int(values.get("qty_rework", "0"), "qty_rework"),
        "qty_reject": parse_non_negative_int(values.get("qty_reject", "0"), "qty_reject"),
        "num_operators": num_operators,
        "reason_code": values.get("reason_code", ""),
        "activity_description": values.get("activity_description", ""),
        "remarks": values.get("remarks", ""),
        "supervisor_checkin_time": parsed_checkin,
    }
    return payload_data, errors


def _resolve_quicklog_selection(
    station_id: str,
    selected_activity_id: str = "",
) -> dict[str, Any]:
    activities = storage.get_activities_for_station(station_id)
    primary = storage.get_primary_activity_for_station(station_id)
    operators = storage.get_operators_for_station(station_id)

    if primary is not None:
        activity_id = primary["activity_id"]
        activity_fixed = True
    elif len(activities) == 1:
        activity_id = activities[0]["activity_id"]
        activity_fixed = True
    else:
        activity_id = selected_activity_id or (activities[0]["activity_id"] if activities else "")
        activity_fixed = False

    selected_activity = next((item for item in activities if item["activity_id"] == activity_id), None)
    return {
        "activities": activities,
        "operators": operators,
        "activity_id": activity_id,
        "activity_fixed": activity_fixed,
        "selected_activity": selected_activity,
    }


def _build_quicklog_context(
    request: Request,
    station_id: str,
    values: dict[str, Any] | None = None,
    errors: dict[str, list[str]] | None = None,
    form_error: str | None = None,
    success_message: str | None = None,
) -> dict[str, Any]:
    station = storage.get_station(station_id)
    if station is None:
        return {
            "request": request,
            "stations": storage.get_stations(),
            "form_error": f"Unknown station_id '{station_id}'",
        }

    if values is None:
        values = _default_form_values(station_id=station_id)

    selection = _resolve_quicklog_selection(
        station_id=station_id,
        selected_activity_id=values.get("activity_id", ""),
    )
    values["activity_id"] = selection["activity_id"]
    operator_ids = values.get("operator_ids")
    if not isinstance(operator_ids, list):
        operator_ids = []
    try:
        operator_slots = max(int(values.get("num_operators", 1)), 1)
    except (TypeError, ValueError):
        operator_slots = 1
    values["operator_ids"] = (operator_ids + [""] * operator_slots)[:operator_slots]

    return {
        "request": request,
        "station": station,
        "work_orders": storage.get_work_orders(active_only=True),
        "recent_logs": storage.get_recent_logs_for_station(station_id, limit=10),
        "precedence_activities": _precedence_activities(),
        "values": values,
        "errors": errors or {},
        "form_error": form_error,
        "success_message": success_message,
        "reason_codes": REASON_CODES,
        **selection,
    }


def _work_order_status_options() -> list[str]:
    return ["Not Started", "In Progress", "On Hold", "Completed", "Cancelled"]


def _work_order_plan_catalog() -> tuple[list[dict[str, str]], dict[str, list[dict[str, str]]]]:
    plan_file = BASE_DIR / "data" / "wo_process_plan.csv"
    if not plan_file.exists() or plan_file.stat().st_size == 0:
        return [], {}

    options_by_wo: dict[str, dict[str, str]] = {}
    steps_by_wo: dict[str, list[dict[str, str]]] = {}
    with plan_file.open("r", newline="", encoding="utf-8") as handle:
        reader = csv.DictReader(handle)
        for row in reader:
            wo_number = (row.get("wo_number", "") or row.get("wo_id", "") or "").strip()
            product = (row.get("product", "") or "").strip()
            step_no = (row.get("step_no", "") or "").strip()
            activity_id = (row.get("activity_id", "") or "").strip()
            activity_name = (row.get("activity_name", "") or "").strip()
            if not wo_number:
                continue
            if wo_number not in options_by_wo:
                options_by_wo[wo_number] = {"wo_id": wo_number, "product": product}
            steps_by_wo.setdefault(wo_number, []).append(
                {
                    "step_no": step_no,
                    "activity_id": activity_id,
                    "activity_name": activity_name,
                }
            )

    options = sorted(options_by_wo.values(), key=lambda item: item["wo_id"])
    for wo_number, steps in steps_by_wo.items():
        steps_by_wo[wo_number] = sorted(
            steps,
            key=lambda item: (
                int(item["step_no"]) if item["step_no"].isdigit() else 999999,
                item["step_no"],
                item["activity_id"],
            ),
        )
    return options, steps_by_wo


def _default_work_order_form_values() -> dict[str, Any]:
    now = _now_dubai()
    return {
        "wo_id": "",
        "new_wo_id": "",
        "product": "",
        "process_stations": "",
        "planned_qty": "1",
        "status": "Not Started",
        "release_time": _format_dt_local(now),
        "due_time": "",
    }


def _parse_dashboard_date(date_text: str) -> date:
    text = (date_text or "").strip()
    if not text:
        return _now_dubai().date()
    try:
        return datetime.strptime(text, "%Y-%m-%d").date()
    except ValueError:
        return _now_dubai().date()


def _parse_positive_int(value: str, default: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    if parsed <= 0:
        return default
    return parsed


def _dashboard_params(date_text: str, window_text: str, stale_text: str) -> tuple[date, int, int, str]:
    target_date = _parse_dashboard_date(date_text)
    window_hours = _parse_positive_int(window_text, DEFAULT_WINDOW_HOURS)
    stale_hours = _parse_positive_int(stale_text, DEFAULT_STALE_HOURS)
    return target_date, window_hours, stale_hours, target_date.isoformat()


def _employee_tracking_range(from_text: str, to_text: str) -> tuple[date, date, str, str]:
    from_raw = (from_text or "").strip()
    to_raw = (to_text or "").strip()

    if not from_raw and not to_raw:
        target = _now_dubai().date()
        return target, target, target.isoformat(), target.isoformat()

    if from_raw and not to_raw:
        target = _parse_dashboard_date(from_raw)
        return target, target, target.isoformat(), target.isoformat()

    if to_raw and not from_raw:
        target = _parse_dashboard_date(to_raw)
        return target, target, target.isoformat(), target.isoformat()

    start_date = _parse_dashboard_date(from_raw)
    end_date = _parse_dashboard_date(to_raw)
    if start_date > end_date:
        start_date, end_date = end_date, start_date
    return start_date, end_date, start_date.isoformat(), end_date.isoformat()


def _employee_tracking_data(
    start_date: date,
    end_date: date,
    selected_operator_id: str = "",
    recent_logs_page: int = 1,
    recent_logs_page_size: int = 25,
    summary_filters: dict[str, str] | None = None,
    summary_sort_key: str = "",
    summary_sort_dir: str = "",
) -> dict[str, Any]:
    operator_rows = storage.get_operators()
    operator_name_map = {row["operator_id"]: row["operator_name"] for row in operator_rows}
    station_name_map = {row["station_id"]: row["station_name"] for row in storage.get_stations()}

    selected_operator = (selected_operator_id or "").strip()
    selected_key = selected_operator.lower()

    per_operator: dict[str, dict[str, Any]] = {}
    recent_logs: list[dict[str, Any]] = []
    totals = {
        "logs_count": 0,
        "qty_good": 0,
        "qty_rework": 0,
        "qty_reject": 0,
        "processing_minutes": 0.0,
    }

    for log in iter_operation_logs():
        ts = parse_dt(log.get("timestamp_created", ""))
        if ts is None:
            continue

        log_date = ts.date()
        if log_date < start_date or log_date > end_date:
            continue

        operator_ids = [
            item.strip()
            for item in (log.get("operator_id", "") or "").split(",")
            if item.strip()
        ]
        if not operator_ids:
            continue

        if selected_key and selected_key not in {item.lower() for item in operator_ids}:
            continue

        operator_label = ", ".join(operator_ids)
        operator_name = ", ".join(operator_name_map.get(item, item) for item in operator_ids)
        station_id = (log.get("station_id", "") or "").strip()
        station_name = station_name_map.get(station_id, station_id)

        qty_good = max(0, to_int(log.get("qty_good", "0")))
        qty_rework = max(0, to_int(log.get("qty_rework", "0")))
        qty_reject = max(0, to_int(log.get("qty_reject", "0")))

        totals["logs_count"] += 1
        totals["qty_good"] += qty_good
        totals["qty_rework"] += qty_rework
        totals["qty_reject"] += qty_reject

        segments = load_time_segments(
            log.get("time_segments", ""),
            start_time=log.get("start_time", ""),
            end_time=log.get("end_time", ""),
        )
        processing_minutes = total_segment_minutes(segments, _positive_int(log.get("num_operators", "1")))
        if processing_minutes > 0:
            totals["processing_minutes"] += processing_minutes

        for operator_id in operator_ids:
            bucket = per_operator.setdefault(
                operator_id,
                {
                    "operator_id": operator_id,
                    "operator_name": operator_name_map.get(operator_id, operator_id),
                    "logs_count": 0,
                    "qty_good": 0,
                    "qty_rework": 0,
                    "qty_reject": 0,
                    "processing_minutes": 0.0,
                    "_wo_ids": set(),
                    "_station_ids": set(),
                },
            )
            bucket["logs_count"] += 1
            bucket["qty_good"] += qty_good
            bucket["qty_rework"] += qty_rework
            bucket["qty_reject"] += qty_reject
            bucket["_wo_ids"].add((log.get("wo_id", "") or "").strip())
            if station_id:
                bucket["_station_ids"].add(station_id)
            bucket["processing_minutes"] += processing_minutes

        recent_logs.append(
            {
                "log_id": log.get("log_id", ""),
                "timestamp_created": log.get("timestamp_created", ""),
                "timestamp_created_display": ts.strftime("%Y-%m-%d %H:%M"),
                "wo_id": log.get("wo_id", ""),
                "station_id": station_id,
                "station_name": station_name,
                "activity_id": log.get("activity_id", ""),
                "operator_id": operator_label,
                "operator_name": operator_name,
                "qty_good": qty_good,
                "qty_rework": qty_rework,
                "qty_reject": qty_reject,
                "processing_minutes": processing_minutes,
            }
        )

    rows = []
    for bucket in per_operator.values():
        rows.append(
            {
                "operator_id": bucket["operator_id"],
                "operator_name": bucket["operator_name"],
                "logs_count": bucket["logs_count"],
                "qty_good": bucket["qty_good"],
                "qty_rework": bucket["qty_rework"],
                "qty_reject": bucket["qty_reject"],
                "processing_minutes": bucket["processing_minutes"],
                "wo_count": len([wo_id for wo_id in bucket["_wo_ids"] if wo_id]),
                "station_count": len(bucket["_station_ids"]),
            }
        )

    active_summary_filters = {key: (value or "").strip() for key, value in (summary_filters or {}).items()}
    if any(active_summary_filters.values()):
        filtered_rows: list[dict[str, Any]] = []
        for row in rows:
            operator_filter = active_summary_filters.get("operator", "").lower()
            if operator_filter:
                operator_text = f"{row.get('operator_id', '')} {row.get('operator_name', '')}".lower()
                if operator_filter not in operator_text:
                    continue

            numeric_ranges = [
                ("logs_count", "logs_from", "logs_to"),
                ("wo_count", "wo_from", "wo_to"),
                ("station_count", "stations_from", "stations_to"),
                ("qty_good", "good_from", "good_to"),
                ("qty_rework", "rework_from", "rework_to"),
                ("qty_reject", "reject_from", "reject_to"),
                ("processing_minutes", "processing_from", "processing_to"),
            ]
            range_failed = False
            for field_name, from_key, to_key in numeric_ranges:
                raw_from = active_summary_filters.get(from_key, "")
                raw_to = active_summary_filters.get(to_key, "")
                value = float(row.get(field_name, 0))
                if raw_from:
                    try:
                        if value < float(raw_from):
                            range_failed = True
                            break
                    except ValueError:
                        pass
                if raw_to:
                    try:
                        if value > float(raw_to):
                            range_failed = True
                            break
                    except ValueError:
                        pass
            if not range_failed:
                filtered_rows.append(row)
        rows = filtered_rows

    sort_key_map = {
        "logs": "logs_count",
        "wo_count": "wo_count",
        "stations": "station_count",
        "good": "qty_good",
        "rework": "qty_rework",
        "reject": "qty_reject",
        "processing": "processing_minutes",
    }
    normalized_sort_key = sort_key_map.get(summary_sort_key, "")
    normalized_sort_dir = "asc" if summary_sort_dir == "asc" else "desc"
    if normalized_sort_key:
        rows.sort(key=lambda row: row.get(normalized_sort_key, 0), reverse=normalized_sort_dir == "desc")
    else:
        rows.sort(key=lambda row: row["operator_id"])
    recent_logs.sort(
        key=lambda row: parse_dt(row.get("timestamp_created", "")) or datetime.min.replace(tzinfo=TIMEZONE),
        reverse=True,
    )

    page_size = max(1, recent_logs_page_size)
    total_recent_logs = len(recent_logs)
    total_recent_log_pages = max(1, (total_recent_logs + page_size - 1) // page_size)
    current_recent_logs_page = min(max(1, recent_logs_page), total_recent_log_pages)
    recent_logs_start = (current_recent_logs_page - 1) * page_size
    recent_logs_end = recent_logs_start + page_size

    return {
        "from_date": start_date.isoformat(),
        "to_date": end_date.isoformat(),
        "selected_operator_id": selected_operator,
        "operators": operator_rows,
        "rows": rows,
        "recent_logs": recent_logs[recent_logs_start:recent_logs_end],
        "recent_logs_total_count": total_recent_logs,
        "recent_logs_page": current_recent_logs_page,
        "recent_logs_page_size": page_size,
        "recent_logs_total_pages": total_recent_log_pages,
        "summary_filters": active_summary_filters,
        "summary_sort_key": summary_sort_key,
        "summary_sort_dir": normalized_sort_dir if normalized_sort_key else "",
        "totals": totals,
    }


@app.get("/")
def home(request: Request) -> HTMLResponse:
    counts = storage.get_counts()
    recent_logs = storage.get_recent_logs(limit=10)
    stations = storage.get_stations()
    work_orders = storage.get_work_orders(active_only=False)
    today = _now_dubai().date()
    station_metrics = compute_all_stations_metrics(
        target_date=today,
        window_hours=DEFAULT_WINDOW_HOURS,
        stale_hours=DEFAULT_STALE_HOURS,
        stations=stations,
        work_orders=work_orders,
    )
    top_bottlenecks = compute_bottlenecks(station_metrics, metric="processing")[:3]
    return templates.TemplateResponse(
        "index.html",
        {
            "request": request,
            **counts,
            "recent_logs": recent_logs,
            "top_bottlenecks": top_bottlenecks,
            "today_date": today.isoformat(),
        },
    )


@app.get("/work-orders")
def work_orders_list(
    request: Request,
    q: str = Query(default=""),
    status: str = Query(default=""),
    view: str = Query(default="active"),
) -> HTMLResponse:
    active_only = view != "all"
    status_filter = status or None
    rows = storage.get_work_orders(active_only=active_only, q=q or None, status=status_filter)
    return templates.TemplateResponse(
        "work_orders.html",
        {
            "request": request,
            "work_orders": rows,
            "q": q,
            "status": status,
            "view": "all" if view == "all" else "active",
            "status_options": _work_order_status_options(),
        },
    )


@app.get("/work-orders/new")
def work_order_new(request: Request) -> HTMLResponse:
    wo_plan_options, wo_plan_steps = _work_order_plan_catalog()
    return templates.TemplateResponse(
        "work_order_new.html",
        {
            "request": request,
            "values": _default_work_order_form_values(),
            "errors": {},
            "form_error": None,
            "status_options": _work_order_status_options(),
            "wo_plan_options": wo_plan_options,
            "wo_plan_steps": wo_plan_steps,
        },
    )


@app.post("/work-orders/new")
def work_order_create(
    request: Request,
    wo_id: str = Form(default=""),
    new_wo_id: str = Form(default=""),
    product: str = Form(default=""),
    process_stations: str = Form(default=""),
    planned_qty: str = Form(default="1"),
    status: str = Form(default="Not Started"),
    release_time: str = Form(default=""),
    due_time: str = Form(default=""),
) -> HTMLResponse:
    wo_plan_options, wo_plan_steps = _work_order_plan_catalog()
    product_by_wo = {item["wo_id"]: item["product"] for item in wo_plan_options}
    selected_wo_id = wo_id.strip()
    manual_wo_id = new_wo_id.strip()
    manual_product = product.strip()
    resolved_wo_id = manual_wo_id or selected_wo_id
    resolved_product = manual_product if manual_wo_id else product_by_wo.get(selected_wo_id, "")

    values = {
        "wo_id": wo_id,
        "new_wo_id": new_wo_id,
        "product": product,
        "process_stations": process_stations,
        "planned_qty": planned_qty,
        "status": status,
        "release_time": release_time,
        "due_time": due_time,
    }
    errors: dict[str, list[str]] = {}

    try:
        planned_qty_int = int(planned_qty)
    except (TypeError, ValueError):
        errors.setdefault("planned_qty", []).append("Must be an integer")
        planned_qty_int = 0

    try:
        parsed_release = _parse_optional_datetime_input(release_time)
    except ValueError as exc:
        errors.setdefault("release_time", []).append(str(exc))
        parsed_release = None

    try:
        parsed_due = _parse_optional_datetime_input(due_time)
    except ValueError as exc:
        errors.setdefault("due_time", []).append(str(exc))
        parsed_due = None

    if not wo_plan_options and not manual_wo_id:
        errors.setdefault("__all__", []).append("WO plan master is missing: data/wo_process_plan.csv")

    if manual_wo_id and selected_wo_id:
        errors.setdefault("__all__", []).append("Choose a WO Number from dropdown or enter a new one, not both")

    if not manual_wo_id and selected_wo_id not in product_by_wo:
        errors.setdefault("wo_id", []).append("Select a valid WO Number from dropdown")

    if not resolved_wo_id:
        errors.setdefault("wo_id", []).append("Select a WO Number or enter a new one")

    if manual_wo_id and not manual_product:
        errors.setdefault("product", []).append("Enter a product name for the new WO Number")

    payload_data = {
        "wo_id": resolved_wo_id,
        "product": resolved_product,
        "planned_qty": planned_qty_int,
        "status": status,
        "release_time": parsed_release,
        "due_time": parsed_due,
        "process_stations": process_stations.strip(),
    }

    if errors:
        return templates.TemplateResponse(
            "work_order_new.html",
            {
                "request": request,
                "values": values,
                "errors": errors,
                "form_error": None,
                "status_options": _work_order_status_options(),
                "wo_plan_options": wo_plan_options,
                "wo_plan_steps": wo_plan_steps,
            },
            status_code=422,
        )

    try:
        wo = WorkOrderCreate.model_validate(payload_data)
    except ValidationError as exc:
        return templates.TemplateResponse(
            "work_order_new.html",
            {
                "request": request,
                "values": values,
                "errors": _errors_by_field(exc),
                "form_error": None,
                "status_options": _work_order_status_options(),
                "wo_plan_options": wo_plan_options,
                "wo_plan_steps": wo_plan_steps,
            },
            status_code=422,
        )

    if storage.work_order_exists(wo.wo_id):
        return templates.TemplateResponse(
            "work_order_new.html",
            {
                "request": request,
                "values": values,
                "errors": {"wo_id": ["WO Number already exists"]},
                "form_error": None,
                "status_options": _work_order_status_options(),
                "wo_plan_options": wo_plan_options,
                "wo_plan_steps": wo_plan_steps,
            },
            status_code=409,
        )

    try:
        storage.append_work_order(
            {
                "wo_id": wo.wo_id,
                "product": wo.product,
                "planned_qty": wo.planned_qty,
                "status": wo.status,
                "release_time": wo.release_time,
                "due_time": wo.due_time,
                "process_stations": wo.process_stations,
                "created_at": _now_dubai(),
            }
        )
    except StorageError as exc:
        return templates.TemplateResponse(
            "work_order_new.html",
            {
                "request": request,
                "values": values,
                "errors": {},
                "form_error": str(exc),
                "status_options": _work_order_status_options(),
                "wo_plan_options": wo_plan_options,
                "wo_plan_steps": wo_plan_steps,
            },
            status_code=422,
        )

    return RedirectResponse(url=f"/work-orders/{wo.wo_id}", status_code=303)


@app.get("/work-orders/{wo_id}")
def work_order_detail(request: Request, wo_id: str) -> HTMLResponse:
    wo = storage.get_work_order(wo_id)
    if wo is None:
        raise HTTPException(status_code=404, detail="Work order not found")

    logs = storage.get_logs_for_wo(wo["wo_id"])
    metrics = storage.compute_wo_metrics(wo, logs)
    activities = {row["activity_id"]: row["activity_name"] for row in storage.read_master_table("activities")}

    log_rows = []
    for row in logs:
        segments = load_time_segments(
            row.get("time_segments", ""),
            start_time=row.get("start_time", ""),
            end_time=row.get("end_time", ""),
        )
        duration_seconds = total_segment_seconds(segments) * _positive_int(row.get("num_operators", "1")) if segments else None
        log_rows.append(
            {
                **row,
                "duration_display": _format_seconds_human(duration_seconds),
                "time_segments_display": format_segments_for_display(segments),
            }
        )

    bottlenecks = [
        {
            "activity_id": activity_id,
            "activity_name": activities.get(activity_id, activity_id),
            "duration_display": _format_seconds_human(seconds),
        }
        for activity_id, seconds in metrics["top_bottlenecks"]
    ]

    return templates.TemplateResponse(
        "work_order_detail.html",
        {
            "request": request,
            "wo": wo,
            "metrics": {
                **metrics,
                "first_start_display": _format_dt_display(metrics["first_start"]),
                "last_end_display": _format_dt_display(metrics["last_end"]),
                "processing_display": _format_seconds_human(metrics["processing_seconds"]),
                "lead_time_display": _format_seconds_human(metrics["lead_time_seconds"]),
            },
            "bottlenecks": bottlenecks,
            "log_rows": log_rows,
        },
    )


@app.get("/dashboard/stations")
def dashboard_stations(
    request: Request,
    date: str = Query(default=""),
    window_hours: str = Query(default=str(DEFAULT_WINDOW_HOURS)),
    stale_hours: str = Query(default=str(DEFAULT_STALE_HOURS)),
) -> HTMLResponse:
    target_date, win_hours, stale_hrs, date_str = _dashboard_params(date, window_hours, stale_hours)
    stations = storage.get_stations()
    work_orders = storage.get_work_orders(active_only=False)
    metrics = compute_all_stations_metrics(
        target_date=target_date,
        window_hours=win_hours,
        stale_hours=stale_hrs,
        stations=stations,
        work_orders=work_orders,
    )
    return templates.TemplateResponse(
        "dashboard_stations.html",
        {
            "request": request,
            "date": date_str,
            "window_hours": win_hours,
            "stale_hours": stale_hrs,
            "metrics": metrics,
        },
    )


@app.get("/dashboard/stations/{station_id}")
def dashboard_station_detail(
    request: Request,
    station_id: str,
    date: str = Query(default=""),
    window_hours: str = Query(default=str(DEFAULT_WINDOW_HOURS)),
    stale_hours: str = Query(default=str(DEFAULT_STALE_HOURS)),
) -> HTMLResponse:
    target_date, win_hours, stale_hrs, date_str = _dashboard_params(date, window_hours, stale_hours)
    station = storage.get_station(station_id)
    if station is None:
        raise HTTPException(status_code=404, detail="Station not found")

    stations = storage.get_stations()
    work_orders = storage.get_work_orders(active_only=False)
    metrics = compute_station_metrics(
        station_id=station_id,
        target_date=target_date,
        window_hours=win_hours,
        stale_hours=stale_hrs,
        stations=stations,
        work_orders=work_orders,
    )
    detail_tables = compute_station_detail_tables(
        station_id=station_id,
        target_date=target_date,
        window_hours=win_hours,
        stale_hours=stale_hrs,
        work_orders=work_orders,
    )

    active_wos = []
    for row in detail_tables["active_wos"]:
        active_wos.append(
            {
                **row,
                "last_update_display": _format_dt_display(row["last_update_time"]),
            }
        )

    return templates.TemplateResponse(
        "dashboard_station_detail.html",
        {
            "request": request,
            "station": station,
            "date": date_str,
            "window_hours": win_hours,
            "stale_hours": stale_hrs,
            "metrics": metrics,
            "active_wos": active_wos,
            "recent_logs": detail_tables["recent_logs"],
            "reasons": detail_tables["reasons"],
        },
    )


@app.get("/dashboard/bottlenecks")
def dashboard_bottlenecks(
    request: Request,
    date: str = Query(default=""),
    metric: str = Query(default="processing"),
    window_hours: str = Query(default=str(DEFAULT_WINDOW_HOURS)),
    stale_hours: str = Query(default=str(DEFAULT_STALE_HOURS)),
) -> HTMLResponse:
    target_date, win_hours, stale_hrs, date_str = _dashboard_params(date, window_hours, stale_hours)
    stations = storage.get_stations()
    work_orders = storage.get_work_orders(active_only=False)
    metrics = compute_all_stations_metrics(
        target_date=target_date,
        window_hours=win_hours,
        stale_hours=stale_hrs,
        stations=stations,
        work_orders=work_orders,
    )
    selected_metric = metric if metric in {"processing", "wip", "stale", "rejects"} else "processing"
    ranked = compute_bottlenecks(metrics, selected_metric)
    explanations = {
        "processing": "Ranks by total reported processing minutes from valid start/end pairs on selected date.",
        "wip": "Ranks by number of active WOs with latest station update inside the selected window.",
        "stale": "Ranks by active WOs whose latest station update is older than stale threshold.",
        "rejects": "Ranks by total rejected quantity logged on selected date.",
    }
    return templates.TemplateResponse(
        "dashboard_bottlenecks.html",
        {
            "request": request,
            "date": date_str,
            "window_hours": win_hours,
            "stale_hours": stale_hrs,
            "metric": selected_metric,
            "ranked": ranked,
            "explanation": explanations[selected_metric],
        },
    )


@app.get("/tracking/employees")
def employee_tracking(
    request: Request,
    from_date: str = Query(default=""),
    to_date: str = Query(default=""),
    operator_id: str = Query(default=""),
    page: int = Query(default=1),
    summary_operator: str = Query(default=""),
    summary_logs_from: str = Query(default=""),
    summary_logs_to: str = Query(default=""),
    summary_wo_from: str = Query(default=""),
    summary_wo_to: str = Query(default=""),
    summary_stations_from: str = Query(default=""),
    summary_stations_to: str = Query(default=""),
    summary_good_from: str = Query(default=""),
    summary_good_to: str = Query(default=""),
    summary_rework_from: str = Query(default=""),
    summary_rework_to: str = Query(default=""),
    summary_reject_from: str = Query(default=""),
    summary_reject_to: str = Query(default=""),
    summary_processing_from: str = Query(default=""),
    summary_processing_to: str = Query(default=""),
    summary_sort: str = Query(default=""),
    summary_sort_dir: str = Query(default=""),
) -> HTMLResponse:
    start_date, end_date, from_date_value, to_date_value = _employee_tracking_range(from_date, to_date)
    summary_filters = {
        "operator": summary_operator,
        "logs_from": summary_logs_from,
        "logs_to": summary_logs_to,
        "wo_from": summary_wo_from,
        "wo_to": summary_wo_to,
        "stations_from": summary_stations_from,
        "stations_to": summary_stations_to,
        "good_from": summary_good_from,
        "good_to": summary_good_to,
        "rework_from": summary_rework_from,
        "rework_to": summary_rework_to,
        "reject_from": summary_reject_from,
        "reject_to": summary_reject_to,
        "processing_from": summary_processing_from,
        "processing_to": summary_processing_to,
    }
    context = _employee_tracking_data(
        start_date=start_date,
        end_date=end_date,
        selected_operator_id=operator_id,
        recent_logs_page=page,
        summary_filters=summary_filters,
        summary_sort_key=summary_sort,
        summary_sort_dir=summary_sort_dir,
    )
    context["from_date"] = from_date_value
    context["to_date"] = to_date_value
    current_page = context["recent_logs_page"]
    filter_params = {
        "from_date": from_date_value,
        "to_date": to_date_value,
        "operator_id": operator_id,
    }
    summary_params = {
        "summary_operator": summary_operator,
        "summary_logs_from": summary_logs_from,
        "summary_logs_to": summary_logs_to,
        "summary_wo_from": summary_wo_from,
        "summary_wo_to": summary_wo_to,
        "summary_stations_from": summary_stations_from,
        "summary_stations_to": summary_stations_to,
        "summary_good_from": summary_good_from,
        "summary_good_to": summary_good_to,
        "summary_rework_from": summary_rework_from,
        "summary_rework_to": summary_rework_to,
        "summary_reject_from": summary_reject_from,
        "summary_reject_to": summary_reject_to,
        "summary_processing_from": summary_processing_from,
        "summary_processing_to": summary_processing_to,
        "summary_sort": summary_sort,
        "summary_sort_dir": summary_sort_dir,
    }
    pagination_params = {**filter_params, **summary_params}
    context["next_url"] = "/tracking/employees?" + urlencode({**pagination_params, "page": current_page})
    context["next_url_param"] = quote(context["next_url"], safe="")
    context["pagination_query"] = urlencode(pagination_params)
    context["export_url"] = "/exports/employee-tracking?" + urlencode(filter_params)
    return templates.TemplateResponse(
        "employee_tracking.html",
        {
            "request": request,
            **context,
        },
    )


@app.get("/exports/employee-tracking")
def export_employee_tracking(
    from_date: str = Query(default=""),
    to_date: str = Query(default=""),
    operator_id: str = Query(default=""),
) -> Response:
    start_date, end_date, from_date_value, to_date_value = _employee_tracking_range(from_date, to_date)
    context = _employee_tracking_data(
        start_date=start_date,
        end_date=end_date,
        selected_operator_id=operator_id,
    )

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(
        [
            "from_date",
            "to_date",
            "selected_operator_id",
            "operator_id",
            "operator_name",
            "logs_count",
            "wo_count",
            "station_count",
            "qty_good",
            "qty_rework",
            "qty_reject",
            "processing_minutes",
        ]
    )
    for row in context["rows"]:
        writer.writerow(
            [
                from_date_value,
                to_date_value,
                operator_id,
                row["operator_id"],
                row["operator_name"],
                row["logs_count"],
                row["wo_count"],
                row["station_count"],
                row["qty_good"],
                row["qty_rework"],
                row["qty_reject"],
                f"{row['processing_minutes']:.2f}",
            ]
        )

    csv_text = output.getvalue()
    filename = f"employee_tracking_{from_date_value}_to_{to_date_value}.csv"
    headers = {"Content-Disposition": f'attachment; filename="{filename}"'}
    return Response(content=csv_text, media_type="text/csv", headers=headers)


@app.get("/exports/daily")
def export_daily(date: str = Query(default="")) -> Response:
    target_date = _parse_dashboard_date(date)
    stations = storage.get_stations()
    work_orders = storage.get_work_orders(active_only=False)
    metrics = compute_all_stations_metrics(
        target_date=target_date,
        window_hours=DEFAULT_WINDOW_HOURS,
        stale_hours=DEFAULT_STALE_HOURS,
        stations=stations,
        work_orders=work_orders,
    )

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(
        [
            "station_id",
            "station_name",
            "logs_count",
            "qty_good",
            "qty_rework",
            "qty_reject",
            "total_processing_minutes",
            "avg_cycle_minutes",
            "wip_count",
            "stale_wip_count",
        ]
    )
    for row in metrics:
        writer.writerow(
            [
                row["station_id"],
                row["station_name"],
                row["logs_count_today"],
                row["qty_good_today"],
                row["qty_rework_today"],
                row["qty_reject_today"],
                f"{row['total_reported_processing_minutes_today']:.2f}",
                f"{row['avg_cycle_minutes_today']:.2f}",
                row["wip_count"],
                row["stale_wip_count"],
            ]
        )

    csv_text = output.getvalue()
    filename = f"daily_station_summary_{target_date.isoformat()}.csv"
    headers = {"Content-Disposition": f'attachment; filename=\"{filename}\"'}
    return Response(content=csv_text, media_type="text/csv", headers=headers)


@app.get("/api/charts/wo-status")
def api_chart_wo_status(date: str = Query(default="")) -> JSONResponse:
    _ = _parse_dashboard_date(date)
    work_orders = storage.get_work_orders(active_only=False)
    counts = count_work_orders_by_status(work_orders)
    labels = ["Not Started", "In Progress", "On Hold", "Completed", "Cancelled"]
    values = [counts.get(label, 0) for label in labels]
    return JSONResponse(content={"labels": labels, "values": values})


@app.get("/api/charts/rejects-rework")
def api_chart_rejects_rework(date: str = Query(default="")) -> JSONResponse:
    target_date = _parse_dashboard_date(date)
    stations = storage.get_stations()
    rows = aggregate_rejects_rework_by_station(target_date=target_date, stations=stations)
    labels = [f"{row['station_id']} {row['station_name']}" for row in rows]
    rejects = [row["rejects"] for row in rows]
    rework = [row["rework"] for row in rows]
    return JSONResponse(content={"labels": labels, "rejects": rejects, "rework": rework})


@app.get("/api/charts/bottlenecks")
def api_chart_bottlenecks(date: str = Query(default="")) -> JSONResponse:
    target_date = _parse_dashboard_date(date)
    stations = storage.get_stations()
    rows = aggregate_processing_minutes_by_station(target_date=target_date, stations=stations)
    labels = [f"{row['station_id']} {row['station_name']}" for row in rows]
    processing_minutes = [round(float(row["processing_minutes"]), 2) for row in rows]
    return JSONResponse(content={"labels": labels, "processing_minutes": processing_minutes})


@app.get("/stations")
def stations_menu(request: Request) -> HTMLResponse:
    return templates.TemplateResponse(
        "stations.html",
        {"request": request, "stations": storage.get_stations()},
    )


@app.get("/stations/{station_id}/quicklog")
def station_quicklog(request: Request, station_id: str) -> HTMLResponse:
    context = _build_quicklog_context(request=request, station_id=station_id)
    if "station" not in context:
        return templates.TemplateResponse("station_select.html", context, status_code=404)
    return templates.TemplateResponse("station_quicklog.html", context)


@app.post("/stations/{station_id}/quicklog")
def station_quicklog_submit(
    request: Request,
    station_id: str,
    supervisor: str = Form(default=""),
    wo_id: str = Form(default=""),
    activity_id: str = Form(default=""),
    activity_description: str = Form(default=""),
    activity_description_other: str = Form(default=""),
    operator_ids: list[str] = Form(default=[]),
    segment_start_times: list[str] = Form(default=[]),
    segment_end_times: list[str] = Form(default=[]),
    start_time: str = Form(default=""),
    end_time: str = Form(default=""),
    qty_good: str = Form(default="0"),
    qty_rework: str = Form(default="0"),
    qty_reject: str = Form(default="0"),
    num_operators: str = Form(default="1"),
    reason_code: str = Form(default=""),
    remarks: str = Form(default=""),
    supervisor_checkin_time: str = Form(default=""),
) -> HTMLResponse:
    values = {
        "supervisor": supervisor,
        "station_id": station_id,
        "wo_id": wo_id,
        "activity_id": activity_id,
        "activity_description": activity_description,
        "activity_description_other": activity_description_other,
        "operator_id": "",
        "operator_ids": operator_ids,
        "segment_start_times": segment_start_times,
        "segment_end_times": segment_end_times,
        "start_time": start_time,
        "end_time": end_time,
        "time_segments": [
            {"start_time": str(segment_start_times[index] if index < len(segment_start_times) else "").strip(),
             "end_time": str(segment_end_times[index] if index < len(segment_end_times) else "").strip()}
            for index in range(max(len(segment_start_times), len(segment_end_times)))
            if str(segment_start_times[index] if index < len(segment_start_times) else "").strip()
            or str(segment_end_times[index] if index < len(segment_end_times) else "").strip()
        ],
        "qty_good": qty_good,
        "qty_rework": qty_rework,
        "qty_reject": qty_reject,
        "num_operators": num_operators,
        "reason_code": reason_code,
        "remarks": remarks,
        "supervisor_checkin_time": supervisor_checkin_time,
    }

    selection = _resolve_quicklog_selection(station_id, activity_id)
    values["activity_id"] = selection["activity_id"]

    payload_data, errors = _coerce_log_payload_from_values(values)
    selected_description = (activity_description or "").strip()
    selected_description_other = (activity_description_other or "").strip()
    if selected_description == "__other__":
        if not selected_description_other:
            errors.setdefault("activity_description_other", []).append("Please enter activity description")
        else:
            selected_description = selected_description_other
    if selected_description and selected_description != "__other__":
        payload_data["activity_description"] = selected_description

    if errors:
        context = _build_quicklog_context(
            request=request,
            station_id=station_id,
            values=values,
            errors=errors,
        )
        if "station" not in context:
            return templates.TemplateResponse("station_select.html", context, status_code=404)
        return templates.TemplateResponse("station_quicklog.html", context, status_code=422)

    try:
        payload = OperationLogCreate.model_validate(payload_data)
    except ValidationError as exc:
        context = _build_quicklog_context(
            request=request,
            station_id=station_id,
            values=values,
            errors=_errors_by_field(exc),
        )
        if "station" not in context:
            return templates.TemplateResponse("station_select.html", context, status_code=404)
        return templates.TemplateResponse("station_quicklog.html", context, status_code=422)

    try:
        storage.append_operation_log(payload.model_dump())
    except StorageError as exc:
        context = _build_quicklog_context(
            request=request,
            station_id=station_id,
            values=values,
            form_error=str(exc),
        )
        if "station" not in context:
            return templates.TemplateResponse("station_select.html", context, status_code=404)
        return templates.TemplateResponse("station_quicklog.html", context, status_code=422)

    refreshed_defaults = _default_form_values(station_id=station_id)
    context = _build_quicklog_context(
        request=request,
        station_id=station_id,
        values=refreshed_defaults,
        success_message="Saved",
    )
    return templates.TemplateResponse("station_quicklog.html", context)


@app.get("/logs/new")
def new_log_form(
    request: Request,
    station_id: str = Query(default=""),
    wo_id: str = Query(default=""),
) -> HTMLResponse:
    if station_id:
        return RedirectResponse(url=f"/stations/{station_id}/quicklog", status_code=303)
    return RedirectResponse(url="/stations", status_code=303)


@app.post("/logs/new")
def create_log(
    request: Request,
    supervisor: str = Form(default=""),
    station_id: str = Form(default=""),
    wo_id: str = Form(default=""),
    activity_id: str = Form(default=""),
    activity_description: str = Form(default=""),
    activity_description_other: str = Form(default=""),
    operator_id: str = Form(default=""),
    start_time: str = Form(default=""),
    end_time: str = Form(default=""),
    qty_good: str = Form(default="0"),
    qty_rework: str = Form(default="0"),
    qty_reject: str = Form(default="0"),
    num_operators: str = Form(default="1"),
    reason_code: str = Form(default=""),
    remarks: str = Form(default=""),
    supervisor_checkin_time: str = Form(default=""),
) -> HTMLResponse:
    target_station_id = (station_id or "").strip()
    if target_station_id:
        return RedirectResponse(url=f"/stations/{target_station_id}/quicklog", status_code=303)
    return RedirectResponse(url="/stations", status_code=303)


@app.get("/logs/{log_id}/edit")
def edit_log_form(request: Request, log_id: str, next: str = Query(default="")) -> HTMLResponse:
    row = storage.get_operation_log(log_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Operation log not found")

    values = _operation_log_form_values(row)
    context = _build_form_context(
        request=request,
        station_id=row["station_id"],
        values=values,
    )
    if "station" not in context:
        return templates.TemplateResponse("station_select.html", context, status_code=404)
    context["log_id"] = row["log_id"]
    context["next_url"] = next or f"/stations/{row['station_id']}/quicklog"
    return templates.TemplateResponse("log_edit.html", context)


@app.post("/logs/{log_id}/edit")
def edit_log_submit(
    request: Request,
    log_id: str,
    supervisor: str = Form(default=""),
    station_id: str = Form(default=""),
    wo_id: str = Form(default=""),
    activity_id: str = Form(default=""),
    activity_description: str = Form(default=""),
    activity_description_other: str = Form(default=""),
    operator_ids: list[str] = Form(default=[]),
    segment_start_times: list[str] = Form(default=[]),
    segment_end_times: list[str] = Form(default=[]),
    start_time: str = Form(default=""),
    end_time: str = Form(default=""),
    qty_good: str = Form(default="0"),
    qty_rework: str = Form(default="0"),
    qty_reject: str = Form(default="0"),
    num_operators: str = Form(default="1"),
    reason_code: str = Form(default=""),
    remarks: str = Form(default=""),
    supervisor_checkin_time: str = Form(default=""),
    next_url: str = Form(default=""),
) -> HTMLResponse:
    target_station_id = (station_id or "").strip()
    values = {
        "supervisor": supervisor,
        "station_id": target_station_id,
        "wo_id": wo_id,
        "activity_id": activity_id,
        "activity_description": activity_description,
        "activity_description_other": activity_description_other,
        "operator_id": "",
        "operator_ids": operator_ids,
        "segment_start_times": segment_start_times,
        "segment_end_times": segment_end_times,
        "start_time": start_time,
        "end_time": end_time,
        "time_segments": [
            {"start_time": str(segment_start_times[index] if index < len(segment_start_times) else "").strip(),
             "end_time": str(segment_end_times[index] if index < len(segment_end_times) else "").strip()}
            for index in range(max(len(segment_start_times), len(segment_end_times)))
            if str(segment_start_times[index] if index < len(segment_start_times) else "").strip()
            or str(segment_end_times[index] if index < len(segment_end_times) else "").strip()
        ],
        "qty_good": qty_good,
        "qty_rework": qty_rework,
        "qty_reject": qty_reject,
        "num_operators": num_operators,
        "reason_code": reason_code,
        "remarks": remarks,
        "supervisor_checkin_time": supervisor_checkin_time,
    }

    payload_data, errors = _coerce_log_payload_from_values(values)
    selected_description = (activity_description or "").strip()
    selected_description_other = (activity_description_other or "").strip()
    if selected_description == "__other__":
        if not selected_description_other:
            errors.setdefault("activity_description_other", []).append("Please enter activity description")
        else:
            selected_description = selected_description_other
    if selected_description and selected_description != "__other__":
        payload_data["activity_description"] = selected_description

    if errors:
        context = _build_form_context(
            request=request,
            station_id=target_station_id,
            values=values,
            errors=errors,
        )
        if "station" not in context:
            return templates.TemplateResponse("station_select.html", context, status_code=404)
        context["log_id"] = log_id
        context["next_url"] = next_url or f"/stations/{target_station_id}/quicklog"
        return templates.TemplateResponse("log_edit.html", context, status_code=422)

    try:
        payload = OperationLogCreate.model_validate(payload_data)
    except ValidationError as exc:
        context = _build_form_context(
            request=request,
            station_id=target_station_id,
            values=values,
            errors=_errors_by_field(exc),
        )
        if "station" not in context:
            return templates.TemplateResponse("station_select.html", context, status_code=404)
        context["log_id"] = log_id
        context["next_url"] = next_url or f"/stations/{target_station_id}/quicklog"
        return templates.TemplateResponse("log_edit.html", context, status_code=422)

    try:
        storage.update_operation_log(log_id, payload.model_dump())
    except StorageError as exc:
        context = _build_form_context(
            request=request,
            station_id=target_station_id,
            values=values,
            form_error=str(exc),
        )
        if "station" not in context:
            return templates.TemplateResponse("station_select.html", context, status_code=404)
        context["log_id"] = log_id
        context["next_url"] = next_url or f"/stations/{target_station_id}/quicklog"
        return templates.TemplateResponse("log_edit.html", context, status_code=422)

    return RedirectResponse(url=next_url or f"/stations/{target_station_id}/quicklog", status_code=303)


@app.post("/logs/{log_id}/delete")
def delete_log(
    log_id: str,
    next_url: str = Form(default=""),
) -> RedirectResponse:
    row = storage.get_operation_log(log_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Operation log not found")

    storage.delete_operation_log(log_id)
    return RedirectResponse(url=next_url or f"/stations/{row['station_id']}/quicklog", status_code=303)


@app.get("/api/options")
def api_options(station_id: str = Query(default="")) -> JSONResponse:
    activities = storage.read_master_table("activities")
    operators = storage.read_master_table("operators")
    if station_id:
        activities = [item for item in activities if item["station_id"] == station_id]
        operators = [item for item in operators if item["station_id"] == station_id]

    data = {
        "stations": storage.get_stations(),
        "work_orders": storage.get_work_orders(active_only=True),
        "activities": sorted(activities, key=lambda item: item["activity_id"]),
        "operators": sorted(operators, key=lambda item: item["operator_id"]),
    }
    return JSONResponse(content=jsonable_encoder(data))
