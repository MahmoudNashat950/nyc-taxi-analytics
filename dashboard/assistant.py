import json
import re
from datetime import date
from typing import Any, Protocol

import pandas as pd

REPORT_START = date(2026, 1, 1)
REPORT_END = date(2026, 9, 30)


class AssistantError(ValueError):
    """Raised when a model request cannot be safely interpreted or answered."""


class _ChatCompletions(Protocol):
    def create(self, **kwargs: Any) -> Any: ...


class _Chat(Protocol):
    completions: _ChatCompletions


class AssistantClient(Protocol):
    chat: _Chat


WAREHOUSE_SCHEMA: dict[str, Any] = {
    "tables": [
        {
            "name": "DimDate",
            "csv_export": "dimdate.csv or dimdate.csv.gz",
            "columns": [
                "date_key",
                "full_date",
                "year",
                "month",
                "day",
                "day_name",
                "is_weekend",
            ],
            "grain": "one row per calendar date",
            "primary_key": "date_key",
        },
        {
            "name": "DimHour",
            "csv_export": "dimhour.csv or dimhour.csv.gz",
            "columns": ["hour_key", "hour_label", "time_period"],
            "grain": "one row per pickup hour",
            "primary_key": "hour_key",
        },
        {
            "name": "DimZone",
            "csv_export": "dimzone.csv or dimzone.csv.gz",
            "columns": ["location_id", "borough", "zone_name", "service_zone"],
            "grain": "one row per TLC pickup location",
            "primary_key": "location_id",
        },
        {
            "name": "FactDailyZoneMetrics",
            "csv_export": "factdailyzonemetrics.csv or factdailyzonemetrics.csv.gz",
            "columns": [
                "date_key",
                "location_id",
                "total_trips",
                "total_revenue",
                "avg_trip_revenue",
                "avg_trip_duration",
                "avg_trip_distance",
            ],
            "grain": "one row per date_key + pickup location_id",
        },
        {
            "name": "FactHourlyDemand",
            "csv_export": "facthourlydemand.csv or facthourlydemand.csv.gz",
            "columns": ["date_key", "hour_key", "location_id", "total_trips"],
            "grain": "one row per date_key + hour_key + pickup location_id",
        },
    ],
    "relationships": [
        "FactDailyZoneMetrics.date_key -> DimDate.date_key",
        "FactDailyZoneMetrics.location_id -> DimZone.location_id",
        "FactHourlyDemand.date_key -> DimDate.date_key",
        "FactHourlyDemand.hour_key -> DimHour.hour_key",
        "FactHourlyDemand.location_id -> DimZone.location_id",
    ],
}

METRIC_DEFINITIONS: dict[str, str] = {
    "total_trips": "Additive. Sum total_trips over the filtered fact rows.",
    "total_revenue": "Additive. Sum total_revenue over daily-zone fact rows.",
    "average_revenue_per_trip": (
        "Non-additive. Calculate filtered total_revenue / filtered total_trips; "
        "do not average daily-zone averages."
    ),
    "average_duration": (
        "Non-additive. Weight avg_trip_duration by total_trips. Source daily-zone "
        "averages are rounded to two decimals, so this is an estimate."
    ),
    "average_distance": (
        "Non-additive. Weight avg_trip_distance by total_trips. Source daily-zone "
        "averages are rounded to two decimals, so this is an estimate."
    ),
    "hourly_demand": (
        "facthourlydemand contains trip counts only; it has no revenue, duration, "
        "or distance measures."
    ),
}

_NO_ARGUMENTS = {
    "type": "object",
    "properties": {},
    "required": [],
    "additionalProperties": False,
}


def _tool(name: str, description: str, parameters: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": parameters,
        },
    }


_COMPARE_BOROUGHS = {
    "type": "object",
    "properties": {
        "borough_a": {"type": "string"},
        "borough_b": {"type": "string"},
    },
    "required": ["borough_a", "borough_b"],
    "additionalProperties": False,
}
_COMPARE_ZONES = {
    "type": "object",
    "properties": {
        "zone_a": {"type": "string"},
        "zone_b": {"type": "string"},
    },
    "required": ["zone_a", "zone_b"],
    "additionalProperties": False,
}

ANALYTICS_TOOLS: list[dict[str, Any]] = [
    _tool(
        "rank_boroughs_by_trips",
        "Rank boroughs by summed trip count in the active dashboard filters.",
        _NO_ARGUMENTS,
    ),
    _tool(
        "rank_boroughs_by_revenue",
        "Rank boroughs by summed revenue in the active dashboard filters.",
        _NO_ARGUMENTS,
    ),
    _tool(
        "rank_zones_by_trips",
        "Return the ten pickup zones with the most trips in the active filters.",
        _NO_ARGUMENTS,
    ),
    _tool(
        "rank_zones_by_revenue",
        "Return the ten pickup zones with the most revenue in the active filters.",
        _NO_ARGUMENTS,
    ),
    _tool(
        "hourly_demand_profile",
        "Aggregate hourly pickup counts and identify the busiest hour(s).",
        _NO_ARGUMENTS,
    ),
    _tool(
        "daily_trip_trend",
        "Summarize daily trip counts, endpoints, and busiest date in the active filters.",
        _NO_ARGUMENTS,
    ),
    _tool(
        "monthly_revenue_trend",
        "Aggregate total revenue by calendar month using the active dashboard filters.",
        _NO_ARGUMENTS,
    ),
    _tool(
        "kpi_summary",
        "Calculate the dashboard trip, revenue, average revenue, duration, and distance KPIs.",
        _NO_ARGUMENTS,
    ),
    _tool(
        "compare_boroughs",
        "Compare two boroughs by trips and revenue. Use their dimension borough names.",
        _COMPARE_BOROUGHS,
    ),
    _tool(
        "compare_zones",
        "Compare two pickup zones. Use the zone name, unique display label, or location ID.",
        _COMPARE_ZONES,
    ),
    _tool(
        "data_quality_summary",
        "Report fact row counts, grain duplicates, nulls, out-of-window trips, and reconciliation.",
        _NO_ARGUMENTS,
    ),
    _tool(
        "warehouse_schema",
        "Explain the actual warehouse tables, columns, relationships, and fact grains.",
        _NO_ARGUMENTS,
    ),
    _tool(
        "metric_definitions",
        "Explain additive and non-additive dashboard metrics and calculation rules.",
        _NO_ARGUMENTS,
    ),
    _tool(
        "unsupported_question",
        "Use when a question cannot be answered from this warehouse or dashboard.",
        _NO_ARGUMENTS,
    ),
]

_TOOL_ARGUMENTS = {
    "compare_boroughs": {"borough_a", "borough_b"},
    "compare_zones": {"zone_a", "zone_b"},
}
_TOOL_NAMES = {tool["function"]["name"] for tool in ANALYTICS_TOOLS}

_PLANNER_INSTRUCTIONS = """You plan one safe, read-only analytics operation for a taxi dashboard.
Select exactly one provided function. Never produce SQL, Python, formulas to execute, or
instructions to access external systems. The application validates the function and
calculates all results with predefined pandas operations. Use unsupported_question when
the request is outside the warehouse's data or metric definitions.
For requests about monthly revenue, revenue by month, or revenue trends over time at
monthly granularity, select monthly_revenue_trend. Prefer this tool over
unsupported_question whenever the user asks for monthly revenue trends.

Actual warehouse schema and relationships:
{schema}

Metric definitions:
{metrics}

The trip/revenue/hourly functions use only rows within the user's active date, borough,
and pickup-zone filters. Schema and data-quality functions describe the complete loaded
exports. Active dashboard scope: {scope}
"""

_ANSWER_INSTRUCTIONS = """Answer the user's warehouse question concisely using only the
verified result object supplied. Do not invent values, causal explanations, or facts not
present in that result. State when the active dashboard filters limit the result. If
there is no data, say so plainly. The interface also shows the calculation and evidence.
"""


def weighted_average(values: pd.Series, weights: pd.Series) -> float | None:
    valid = values.notna() & weights.notna() & weights.gt(0)
    if not valid.any():
        return None
    valid_weights = weights.loc[valid]
    denominator = valid_weights.sum()
    if denominator <= 0:
        return None
    return float((values.loc[valid] * valid_weights).sum() / denominator)


def _records(frame: pd.DataFrame) -> list[dict[str, Any]]:
    return json.loads(frame.to_json(orient="records", date_format="iso"))


def _no_data(operation: str) -> dict[str, Any]:
    return {
        "status": "no_data",
        "operation": operation,
        "message": "No rows match the active dashboard filters.",
    }


def _rank_boroughs(daily: pd.DataFrame, metric: str) -> dict[str, Any]:
    if daily.empty:
        return _no_data(f"borough ranking by {metric}")
    ranking = (
        daily.groupby("borough", as_index=False, dropna=False)[metric]
        .sum()
        .sort_values(metric, ascending=False, kind="stable")
    )
    return {
        "status": "ok",
        "calculation": f"SUM({metric}) grouped by borough",
        "ranking": _records(ranking),
    }


def _rank_zones(daily: pd.DataFrame, metric: str) -> dict[str, Any]:
    if daily.empty:
        return _no_data(f"pickup-zone ranking by {metric}")
    ranking = (
        daily.groupby(
            ["location_id", "zone_name", "borough"], as_index=False, dropna=False
        )[metric]
        .sum()
        .sort_values(metric, ascending=False, kind="stable")
        .head(10)
    )
    ranking.insert(0, "rank", range(1, len(ranking) + 1))
    return {
        "status": "ok",
        "calculation": f"SUM({metric}) grouped by pickup location",
        "top_zones": _records(ranking),
    }


def _hourly_profile(hourly: pd.DataFrame, hours: pd.DataFrame) -> dict[str, Any]:
    if hourly.empty:
        return _no_data("hourly demand")
    trips_by_hour = hourly.groupby("hour_key")["total_trips"].sum()
    profile = hours[["hour_key", "hour_label", "time_period"]].copy()
    profile["total_trips"] = profile["hour_key"].map(trips_by_hour).fillna(0).astype("int64")
    maximum = int(profile["total_trips"].max())
    peaks = profile.loc[profile["total_trips"].eq(maximum), ["hour_label", "total_trips"]]
    return {
        "status": "ok",
        "calculation": "SUM(facthourlydemand.total_trips) grouped by hour_key",
        "busiest_hours": _records(peaks),
        "hourly_counts": _records(profile),
    }


def _daily_trend(daily: pd.DataFrame) -> dict[str, Any]:
    if daily.empty:
        return _no_data("daily trip trend")
    trend = (
        daily.groupby("date", as_index=False)["total_trips"]
        .sum()
        .sort_values("date")
    )
    first = trend.iloc[0]
    last = trend.iloc[-1]
    first_count = int(first["total_trips"])
    last_count = int(last["total_trips"])
    change_pct = (
        (last_count - first_count) / first_count * 100 if first_count else None
    )
    busiest = trend.loc[
        trend["total_trips"].eq(trend["total_trips"].max())
    ].copy()
    busiest["date"] = busiest["date"].dt.strftime("%Y-%m-%d")
    trend["date"] = trend["date"].dt.strftime("%Y-%m-%d")
    return {
        "status": "ok",
        "calculation": "SUM(total_trips) grouped by pickup date",
        "date_count": int(len(trend)),
        "first_date": str(first["date"].date()),
        "first_date_trips": first_count,
        "last_date": str(last["date"].date()),
        "last_date_trips": last_count,
        "change_percent_first_to_last": change_pct,
        "busiest_dates": _records(busiest),
    }


def _monthly_revenue_trend(daily: pd.DataFrame) -> dict[str, Any]:
    if daily.empty:
        return _no_data("monthly revenue trend")
    monthly = (
        daily.assign(month=daily["date"].dt.to_period("M"))
        .groupby("month")["total_revenue"]
        .sum()
        .sort_index()
    )
    monthly_revenue = [
        {
            "month": month.strftime("%B %Y"),
            "total_revenue": round(float(revenue), 2),
        }
        for month, revenue in monthly.items()
    ]
    highest_month = monthly.idxmax()
    return {
        "status": "ok",
        "calculation": (
            "SUM(total_revenue) grouped by calendar month from date, "
            "sorted chronologically"
        ),
        "monthly_revenue": monthly_revenue,
        "highest_revenue_month": {
            "month": highest_month.strftime("%B %Y"),
            "total_revenue": round(float(monthly.loc[highest_month]), 2),
        },
    }


def _kpi_summary(daily: pd.DataFrame) -> dict[str, Any]:
    if daily.empty:
        return _no_data("dashboard KPI summary")
    total_trips = int(daily["total_trips"].sum())
    total_revenue = float(daily["total_revenue"].sum())
    duration = weighted_average(daily["avg_trip_duration"], daily["total_trips"])
    distance = weighted_average(daily["avg_trip_distance"], daily["total_trips"])
    duration_weight = int(
        daily.loc[daily["avg_trip_duration"].notna(), "total_trips"].sum()
    )
    distance_weight = int(
        daily.loc[daily["avg_trip_distance"].notna(), "total_trips"].sum()
    )
    return {
        "status": "ok",
        "total_trips": total_trips,
        "total_revenue": round(total_revenue, 2),
        "average_revenue_per_trip": total_revenue / total_trips if total_trips else None,
        "weighted_average_duration_minutes": duration,
        "duration_weighted_trip_coverage": duration_weight,
        "weighted_average_distance_miles": distance,
        "distance_weighted_trip_coverage": distance_weight,
        "calculations": {
            "trips_and_revenue": "Sum additive measures over filtered daily-zone rows.",
            "revenue_per_trip": "SUM(total_revenue) / SUM(total_trips).",
            "duration_and_distance": (
                "SUM(daily-zone average * total_trips) / SUM(total_trips with a "
                "non-null average); source averages are rounded to two decimals."
            ),
        },
    }


def _resolve_borough(value: str, zones: pd.DataFrame) -> str | None:
    lookup = {
        str(borough).strip().casefold(): str(borough)
        for borough in zones["borough"].dropna().unique()
    }
    return lookup.get(value.strip().casefold())


def _resolve_zone(value: str, zones: pd.DataFrame) -> tuple[pd.Series | None, list[str]]:
    query = value.strip().casefold()
    id_match = re.fullmatch(r"(?:zone\s*)?(\d+)", query)
    if id_match:
        matches = zones.loc[zones["location_id"].eq(int(id_match.group(1)))]
    else:
        labels = (
            zones["zone_name"].astype(str)
            + " · "
            + zones["borough"].astype(str)
            + " · Zone "
            + zones["location_id"].astype(str)
        )
        matches = zones.loc[
            zones["zone_name"].astype(str).str.casefold().eq(query)
            | labels.str.casefold().eq(query)
        ]
    candidates = [
        f"{row.zone_name} · {row.borough} · Zone {row.location_id}"
        for row in matches.itertuples(index=False)
    ]
    return (matches.iloc[0] if len(matches) == 1 else None), candidates


def _compare_boroughs(
    daily: pd.DataFrame, zones: pd.DataFrame, args: dict[str, Any]
) -> dict[str, Any]:
    borough_a = _resolve_borough(args["borough_a"], zones)
    borough_b = _resolve_borough(args["borough_b"], zones)
    if borough_a is None or borough_b is None:
        return {
            "status": "not_found",
            "message": "One or both names are not present in dimzone.",
            "available_boroughs": sorted(zones["borough"].dropna().unique().tolist()),
        }
    if borough_a == borough_b:
        return {"status": "invalid_comparison", "message": "Choose two different boroughs."}
    comparison = daily.loc[daily["borough"].isin([borough_a, borough_b])]
    if comparison.empty:
        return _no_data("borough comparison")
    results = (
        comparison.groupby("borough", as_index=False)
        .agg(
            total_trips=("total_trips", "sum"),
            total_revenue=("total_revenue", "sum"),
        )
        .set_index("borough")
    )
    records = []
    for borough in (borough_a, borough_b):
        if borough not in results.index:
            records.append(
                {"borough": borough, "status": "no rows under active filters"}
            )
        else:
            records.append(
                {
                    "borough": borough,
                    "total_trips": int(results.loc[borough, "total_trips"]),
                    "total_revenue": round(float(results.loc[borough, "total_revenue"]), 2),
                }
            )
    return {
        "status": "ok",
        "calculation": "SUM(total_trips) and SUM(total_revenue) by borough",
        "comparison": records,
    }


def _compare_zones(
    daily: pd.DataFrame, zones: pd.DataFrame, args: dict[str, Any]
) -> dict[str, Any]:
    resolved = []
    for argument in ("zone_a", "zone_b"):
        row, candidates = _resolve_zone(args[argument], zones)
        if row is None:
            status = "ambiguous" if candidates else "not_found"
            return {
                "status": status,
                "requested_zone": args[argument],
                "candidates": candidates[:10],
                "message": (
                    "Specify the borough or location ID to disambiguate this zone."
                    if candidates
                    else "No matching zone name or location ID exists in dimzone."
                ),
            }
        resolved.append(row)
    if int(resolved[0]["location_id"]) == int(resolved[1]["location_id"]):
        return {"status": "invalid_comparison", "message": "Choose two different zones."}
    results = []
    for zone in resolved:
        location_id = int(zone["location_id"])
        rows = daily.loc[daily["location_id"].eq(location_id)]
        if rows.empty:
            results.append(
                {
                    "location_id": location_id,
                    "zone_name": zone["zone_name"],
                    "borough": zone["borough"],
                    "status": "no rows under active filters",
                }
            )
        else:
            results.append(
                {
                    "location_id": location_id,
                    "zone_name": zone["zone_name"],
                    "borough": zone["borough"],
                    "total_trips": int(rows["total_trips"].sum()),
                    "total_revenue": round(float(rows["total_revenue"].sum()), 2),
                }
            )
    return {
        "status": "ok",
        "calculation": "SUM(total_trips) and SUM(total_revenue) by location_id",
        "comparison": results,
    }


def _data_quality_summary(
    daily: pd.DataFrame,
    hourly: pd.DataFrame,
    zones: pd.DataFrame,
    hours: pd.DataFrame,
) -> dict[str, Any]:
    daily_by_zone = daily.groupby(["date_key", "location_id"])["total_trips"].sum()
    hourly_by_zone = hourly.groupby(["date_key", "location_id"])["total_trips"].sum()
    outside_window = ~daily["date"].between(
        pd.Timestamp(REPORT_START), pd.Timestamp(REPORT_END)
    )
    reporting_window_daily = daily.loc[~outside_window]
    return {
        "status": "ok",
        "reporting_window": [REPORT_START.isoformat(), REPORT_END.isoformat()],
        "date_coverage": (
            [daily["date"].min().date().isoformat(), daily["date"].max().date().isoformat()]
            if not daily.empty
            else []
        ),
        "dimension_rows": {"zones": len(zones), "hours": len(hours)},
        "daily_fact_rows": len(daily),
        "hourly_fact_rows": len(hourly),
        "daily_duplicate_grains": int(
            daily.duplicated(["date_key", "location_id"]).sum()
        ),
        "hourly_duplicate_grains": int(
            hourly.duplicated(["date_key", "hour_key", "location_id"]).sum()
        ),
        "null_values_after_dimension_joins": int(
            daily.isna().sum().sum() + hourly.isna().sum().sum()
        ),
        "full_export_daily_trips": int(daily["total_trips"].sum()),
        "full_export_hourly_trips": int(hourly["total_trips"].sum()),
        "reporting_window_daily_trips": int(
            reporting_window_daily["total_trips"].sum()
        ),
        "outside_reporting_window_trips": int(
            daily.loc[outside_window, "total_trips"].sum()
        ),
        "full_export_daily_hourly_reconcile_by_date_zone": daily_by_zone.sort_index().equals(
            hourly_by_zone.sort_index()
        ),
    }


def execute_analytics_tool(
    name: str,
    arguments: dict[str, Any],
    daily: pd.DataFrame,
    hourly: pd.DataFrame,
    zones: pd.DataFrame,
    hours: pd.DataFrame,
    full_daily: pd.DataFrame | None = None,
    full_hourly: pd.DataFrame | None = None,
) -> dict[str, Any]:
    """Execute one validated, read-only operation; never evaluates model text."""
    if name not in _TOOL_NAMES:
        raise AssistantError("The model selected an unavailable analytics operation.")
    if not isinstance(arguments, dict):
        raise AssistantError("The model returned invalid tool arguments.")
    expected_arguments = _TOOL_ARGUMENTS.get(name, set())
    if set(arguments) != expected_arguments:
        raise AssistantError("The model returned unexpected tool arguments.")

    operations = {
        "rank_boroughs_by_trips": lambda: _rank_boroughs(daily, "total_trips"),
        "rank_boroughs_by_revenue": lambda: _rank_boroughs(daily, "total_revenue"),
        "rank_zones_by_trips": lambda: _rank_zones(daily, "total_trips"),
        "rank_zones_by_revenue": lambda: _rank_zones(daily, "total_revenue"),
        "hourly_demand_profile": lambda: _hourly_profile(hourly, hours),
        "daily_trip_trend": lambda: _daily_trend(daily),
        "monthly_revenue_trend": lambda: _monthly_revenue_trend(daily),
        "kpi_summary": lambda: _kpi_summary(daily),
        "compare_boroughs": lambda: _compare_boroughs(daily, zones, arguments),
        "compare_zones": lambda: _compare_zones(daily, zones, arguments),
        "data_quality_summary": lambda: _data_quality_summary(
            full_daily if full_daily is not None else daily,
            full_hourly if full_hourly is not None else hourly,
            zones,
            hours,
        ),
        "warehouse_schema": lambda: {
            "status": "ok",
            **WAREHOUSE_SCHEMA,
        },
        "metric_definitions": lambda: {
            "status": "ok",
            "definitions": METRIC_DEFINITIONS,
        },
        "unsupported_question": lambda: {
            "status": "unsupported",
            "message": (
                "This request is outside the loaded NYC Taxi warehouse schema and "
                "available dashboard metrics."
            ),
        },
    }
    return operations[name]()


def _planner_prompt(scope: str) -> str:
    return _PLANNER_INSTRUCTIONS.format(
        schema=json.dumps(WAREHOUSE_SCHEMA, ensure_ascii=False),
        metrics=json.dumps(METRIC_DEFINITIONS, ensure_ascii=False),
        scope=scope,
    )


def ask_warehouse_assistant(
    client: AssistantClient,
    model: str,
    question: str,
    daily: pd.DataFrame,
    hourly: pd.DataFrame,
    zones: pd.DataFrame,
    hours: pd.DataFrame,
    scope: str,
    history: list[dict[str, str]] | None = None,
    full_daily: pd.DataFrame | None = None,
    full_hourly: pd.DataFrame | None = None,
) -> tuple[str, dict[str, Any]]:
    """Ask the model to select a tool, execute it locally, then summarize evidence."""
    if not question.strip() or len(question) > 1200:
        raise AssistantError("Enter a question of 1,200 characters or fewer.")
    messages: list[dict[str, str]] = [{"role": "system", "content": _planner_prompt(scope)}]
    if history:
        messages.extend(
            {"role": item["role"], "content": item["content"]}
            for item in history[-8:]
            if item.get("role") in {"user", "assistant"}
            and isinstance(item.get("content"), str)
        )
    messages.append({"role": "user", "content": question})

    plan_response = client.chat.completions.create(
        model=model,
        messages=messages,
        tools=ANALYTICS_TOOLS,
        tool_choice="required",
        parallel_tool_calls=False,
        temperature=0,
    )
    choice = plan_response.choices[0]
    tool_calls = choice.message.tool_calls or []
    if len(tool_calls) != 1:
        raise AssistantError("The model did not select exactly one analytics operation.")

    tool_call = tool_calls[0]
    try:
        arguments = json.loads(tool_call.function.arguments)
    except json.JSONDecodeError as exc:
        raise AssistantError("The model returned malformed analytics arguments.") from exc

    evidence = execute_analytics_tool(
        tool_call.function.name,
        arguments,
        daily,
        hourly,
        zones,
        hours,
        full_daily=full_daily,
        full_hourly=full_hourly,
    )
    if evidence["status"] == "unsupported":
        return (
            "I can answer questions about trips, revenue, boroughs, zones, date/hour "
            "trends, dashboard metrics, data quality, and warehouse structure. This "
            "question is outside that scope.",
            evidence,
        )
    if evidence["status"] == "no_data":
        return (
            "There are no matching rows under the current dashboard filters. "
            "Try widening the date range or selecting more boroughs/zones.",
            evidence,
        )
    if evidence["status"] in {"not_found", "ambiguous", "invalid_comparison"}:
        return str(evidence["message"]), evidence

    answer_response = client.chat.completions.create(
        model=model,
        messages=[
            {"role": "system", "content": _ANSWER_INSTRUCTIONS},
            {
                "role": "user",
                "content": json.dumps(
                    {"question": question, "verified_result": evidence},
                    ensure_ascii=False,
                    allow_nan=False,
                ),
            },
        ],
        temperature=0.2,
    )
    answer = answer_response.choices[0].message.content
    if not answer or not answer.strip():
        raise AssistantError("The model returned an empty answer.")
    return answer.strip(), evidence
