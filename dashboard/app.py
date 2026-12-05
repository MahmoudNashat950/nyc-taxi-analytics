from datetime import date
import os
from pathlib import Path
from textwrap import dedent
from typing import Any, Final

import pandas as pd
import plotly.express as px
import plotly.graph_objects as go
import streamlit as st
from dotenv import load_dotenv
from openai import APIConnectionError, APIError, AuthenticationError, OpenAI, RateLimitError

try:
    from streamlit.errors import StreamlitSecretNotFoundError
except ImportError:
    class StreamlitSecretNotFoundError(Exception):
        pass

from assistant import (
    REPORT_END,
    REPORT_START,
    AssistantError,
    ask_warehouse_assistant,
    weighted_average,
)

DATA_DIR: Final = Path(__file__).parent / "data"
load_dotenv(Path(__file__).parent / ".env", override=False)
TAXI_YELLOW: Final = "#F4C542"
NAVY: Final = "#142D4E"
THEME_CONFIG: Final[dict[str, dict[str, str]]] = {
    "dark": {
        "background": "#0B0B0B",
        "sidebar": "#111111",
        "card": "#191919",
        "accent": TAXI_YELLOW,
        "text": "#F5F5F5",
        "secondary_text": "#A3A3A3",
        "border": "#303030",
        "success": "#22C55E",
        "error": "#EF4444",
        "grid": "#303030",
        "accent_soft": "#332B12",
        "accent_text": TAXI_YELLOW,
        "chart_secondary": "#F5F5F5",
        "color_scheme": "dark",
    },
    "light": {
        "background": "#FFFFFF",
        "sidebar": "#F6F8FA",
        "card": "#FFFFFF",
        "accent": TAXI_YELLOW,
        "text": "#172033",
        "secondary_text": "#64748B",
        "border": "#E5EAF0",
        "success": "#087848",
        "error": "#B42318",
        "grid": "#EEF2F6",
        "accent_soft": "#FFF8DE",
        "accent_text": "#94720B",
        "chart_secondary": NAVY,
        "color_scheme": "light",
    },
}

DATA_FILE_CANDIDATES: Final = {
    "daily": ("factdailyzonemetrics.csv", "factdailyzonemetrics.csv.gz"),
    "hourly": ("facthourlydemand.csv", "facthourlydemand.csv.gz"),
    "zones": ("dimzone.csv", "dimzone.csv.gz"),
    "dates": ("dimdate.csv", "dimdate.csv.gz"),
    "hours": ("dimhour.csv", "dimhour.csv.gz"),
}


class DashboardDataError(ValueError):
    """Raised when an export is missing or fails a dashboard data contract."""


def _require_columns(frame: pd.DataFrame, table: str, required: set[str]) -> None:
    missing = required.difference(frame.columns)
    if missing:
        raise DashboardDataError(
            f"{table} is missing required columns: {', '.join(sorted(missing))}."
        )


def _require_unique(frame: pd.DataFrame, table: str, keys: list[str]) -> None:
    duplicates = frame.duplicated(keys, keep=False)
    if duplicates.any():
        examples = frame.loc[duplicates, keys].head(3).to_dict("records")
        raise DashboardDataError(
            f"{table} contains duplicate rows at grain {keys}; examples: {examples}."
        )


def _coerce_numeric(
    frame: pd.DataFrame,
    table: str,
    columns: list[str],
    nullable: frozenset[str] = frozenset(),
) -> None:
    for column in columns:
        frame[column] = pd.to_numeric(frame[column], errors="coerce")
        if column not in nullable and frame[column].isna().any():
            raise DashboardDataError(f"{table}.{column} contains missing or invalid values.")
        if frame[column].isin([float("inf"), float("-inf")]).any():
            raise DashboardDataError(f"{table}.{column} contains non-finite values.")


def _validate_fact_values(frame: pd.DataFrame, table: str) -> None:
    trips = frame["total_trips"]
    if (trips < 0).any() or (trips % 1 != 0).any():
        raise DashboardDataError(f"{table}.total_trips must contain non-negative integers.")
    frame["total_trips"] = trips.astype("int64")


def _resolve_export_paths(data_dir: Path) -> dict[str, Path]:
    resolved: dict[str, Path] = {}
    missing: list[str] = []
    ambiguous: list[str] = []
    for table, filenames in DATA_FILE_CANDIDATES.items():
        matches = [
            data_dir / filename
            for filename in filenames
            if (data_dir / filename).is_file()
        ]
        if not matches:
            missing.append(f"{table}: {' or '.join(filenames)}")
        elif len(matches) > 1:
            ambiguous.append(f"{table}: {', '.join(path.name for path in matches)}")
        else:
            resolved[table] = matches[0]

    if missing:
        raise DashboardDataError(
            f"Missing dashboard exports in {data_dir}: {'; '.join(missing)}."
        )
    if ambiguous:
        raise DashboardDataError(
            "Multiple file formats exist for the same dashboard export; keep one "
            f"variant per table: {'; '.join(ambiguous)}."
        )
    return resolved


@st.cache_data(show_spinner="Loading the local taxi exports...", max_entries=1)
def load_data(
    data_dir: Path | None = None,
) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    export_dir = DATA_DIR if data_dir is None else data_dir
    export_paths = _resolve_export_paths(export_dir)

    try:
        exports = {
            name: pd.read_csv(
                path,
                compression="infer",
                keep_default_na=False,
                na_values=[""],
                low_memory=False,
            )
            for name, path in export_paths.items()
        }
    except (
        OSError,
        UnicodeDecodeError,
        pd.errors.EmptyDataError,
        pd.errors.ParserError,
    ) as exc:
        raise DashboardDataError(f"Unable to read a dashboard CSV export: {exc}") from exc

    daily = exports["daily"]
    hourly = exports["hourly"]
    zones = exports["zones"]
    dates = exports["dates"]
    hours = exports["hours"]

    _require_columns(
        daily,
        "factdailyzonemetrics",
        {
            "date_key",
            "location_id",
            "total_trips",
            "total_revenue",
            "avg_trip_revenue",
            "avg_trip_duration",
            "avg_trip_distance",
        },
    )
    _require_columns(
        hourly,
        "facthourlydemand",
        {"date_key", "hour_key", "location_id", "total_trips"},
    )
    _require_columns(
        zones, "dimzone", {"location_id", "borough", "zone_name", "service_zone"}
    )
    _require_columns(
        dates,
        "dimdate",
        {"date_key", "full_date", "year", "month", "day", "day_name", "is_weekend"},
    )
    _require_columns(hours, "dimhour", {"hour_key", "hour_label", "time_period"})

    for frame, table, columns in (
        (daily, "factdailyzonemetrics", ["date_key", "location_id"]),
        (hourly, "facthourlydemand", ["date_key", "hour_key", "location_id"]),
        (zones, "dimzone", ["location_id"]),
        (dates, "dimdate", ["date_key"]),
        (hours, "dimhour", ["hour_key"]),
    ):
        _coerce_numeric(frame, table, columns)
        for column in columns:
            frame[column] = frame[column].astype("int64")

    _coerce_numeric(
        daily,
        "factdailyzonemetrics",
        [
            "total_trips",
            "total_revenue",
            "avg_trip_revenue",
            "avg_trip_duration",
            "avg_trip_distance",
        ],
        nullable=frozenset({"avg_trip_duration", "avg_trip_distance"}),
    )
    _coerce_numeric(hourly, "facthourlydemand", ["total_trips"])
    _validate_fact_values(daily, "factdailyzonemetrics")
    _validate_fact_values(hourly, "facthourlydemand")

    dates["full_date"] = pd.to_datetime(dates["full_date"], errors="coerce")
    if dates["full_date"].isna().any():
        raise DashboardDataError("dimdate.full_date contains missing or invalid dates.")
    expected_date_keys = dates["full_date"].dt.strftime("%Y%m%d").astype("int64")
    if not dates["date_key"].equals(expected_date_keys):
        raise DashboardDataError("dimdate.date_key values do not match full_date.")

    zones["borough"] = zones["borough"].fillna("Unknown Borough")
    zones["zone_name"] = zones["zone_name"].fillna("Unknown Zone")
    zones["service_zone"] = zones["service_zone"].fillna("Unknown Service Zone")
    zones["borough"] = zones["borough"].astype(str)
    zones["zone_name"] = zones["zone_name"].astype(str)
    zones["service_zone"] = zones["service_zone"].astype(str)
    hours["time_period"] = hours["time_period"].fillna("Unknown").astype(str)
    if hours["hour_label"].isna().any():
        raise DashboardDataError("dimhour.hour_label contains missing values.")

    _require_unique(dates, "dimdate", ["date_key"])
    _require_unique(dates, "dimdate", ["full_date"])
    _require_unique(hours, "dimhour", ["hour_key"])
    _require_unique(zones, "dimzone", ["location_id"])
    _require_unique(daily, "factdailyzonemetrics", ["date_key", "location_id"])
    _require_unique(
        hourly,
        "facthourlydemand",
        ["date_key", "hour_key", "location_id"],
    )
    if set(hours["hour_key"]) != set(range(24)):
        raise DashboardDataError("dimhour must define every hour_key from 0 through 23.")

    daily = daily.merge(
        dates[["date_key", "full_date"]],
        on="date_key",
        how="left",
        validate="many_to_one",
    ).rename(columns={"full_date": "date"})
    daily = daily.merge(
        zones[["location_id", "borough", "zone_name", "service_zone"]],
        on="location_id",
        how="left",
        validate="many_to_one",
    )
    hourly = hourly.merge(
        dates[["date_key", "full_date"]],
        on="date_key",
        how="left",
        validate="many_to_one",
    ).rename(columns={"full_date": "date"})
    hourly = hourly.merge(
        hours[["hour_key", "hour_label", "time_period"]],
        on="hour_key",
        how="left",
        validate="many_to_one",
    )
    hourly = hourly.merge(
        zones[["location_id", "borough", "zone_name", "service_zone"]],
        on="location_id",
        how="left",
        validate="many_to_one",
    )

    for frame, table, columns in (
        (
            daily,
            "factdailyzonemetrics",
            ["date", "borough", "zone_name", "service_zone"],
        ),
        (
            hourly,
            "facthourlydemand",
            [
                "date",
                "hour_label",
                "time_period",
                "borough",
                "zone_name",
                "service_zone",
            ],
        ),
    ):
        if frame[columns].isna().any().any():
            raise DashboardDataError(
                f"{table} contains keys that do not resolve to their dimensions."
            )

    daily_by_zone = daily.groupby(["date_key", "location_id"])["total_trips"].sum()
    hourly_by_zone = hourly.groupby(["date_key", "location_id"])["total_trips"].sum()
    if not daily_by_zone.sort_index().equals(hourly_by_zone.sort_index()):
        raise DashboardDataError(
            "Daily and hourly fact trip counts do not reconcile by date and pickup zone."
        )

    if set(hourly["hour_key"].unique()).difference(set(hours["hour_key"])):
        raise DashboardDataError("facthourlydemand contains an unmatched hour_key.")

    return daily, hourly, zones, hours.sort_values("hour_key")


def _format_weighted(value: float | None, suffix: str) -> str:
    return f"{value:,.1f} {suffix}" if value is not None else "N/A"


def _reset_zones_for_borough_change(zones: pd.DataFrame) -> None:
    st.session_state["all_zones_filter"] = True
    st.session_state["zone_filter"] = []


def _style_figure(
    figure: go.Figure, theme: dict[str, str], height: int = 360
) -> go.Figure:
    figure.update_layout(
        template="plotly_dark" if theme["color_scheme"] == "dark" else "plotly_white",
        height=height,
        margin={"l": 16, "r": 12, "t": 20, "b": 20},
        paper_bgcolor=theme["card"],
        plot_bgcolor=theme["card"],
        font={
            "family": "Inter, Segoe UI, sans-serif",
            "color": theme["text"],
            "size": 12,
        },
        colorway=[theme["accent"], theme["chart_secondary"]],
        hoverlabel={
            "bgcolor": theme["sidebar"],
            "font_color": theme["text"],
            "bordercolor": theme["border"],
        },
        legend={
            "orientation": "h",
            "yanchor": "bottom",
            "y": 1.02,
            "x": 0,
            "font": {"size": 11, "color": theme["secondary_text"]},
        },
    )
    figure.update_xaxes(
        showgrid=False,
        linecolor=theme["border"],
        zeroline=False,
        tickfont={"color": theme["secondary_text"]},
        title_font_color=theme["secondary_text"],
    )
    figure.update_yaxes(
        showgrid=True,
        gridcolor=theme["grid"],
        linecolor=theme["border"],
        zeroline=False,
        tickformat=",.0f",
        tickfont={"color": theme["secondary_text"]},
        title_font_color=theme["secondary_text"],
    )
    return figure


def _show_plot(figure: go.Figure, key: str, theme: dict[str, str]) -> None:
    st.plotly_chart(
        _style_figure(figure, theme),
        width="stretch",
        theme=None,
        config={"displayModeBar": False, "responsive": True},
        key=key,
    )


def _style_dataframe(
    frame: pd.DataFrame, theme: dict[str, str]
) -> Any:
    return frame.style.set_table_styles(
        [
            {
                "selector": "table",
                "props": [
                    ("background-color", theme["card"]),
                    ("color", theme["text"]),
                    ("border-color", theme["border"]),
                ],
            },
            {
                "selector": "th",
                "props": [
                    ("background-color", theme["sidebar"]),
                    ("color", theme["text"]),
                    ("border-color", theme["border"]),
                ],
            },
            {
                "selector": "td",
                "props": [("border-color", theme["border"])],
            },
        ]
    )


def _render_dataframe(frame: pd.DataFrame, theme: dict[str, str]) -> None:
    styled_frame = _style_dataframe(frame, theme)
    max_elements = pd.get_option("styler.render.max_elements")
    if frame.size > max_elements:
        with pd.option_context("styler.render.max_elements", frame.size):
            st.dataframe(styled_frame, hide_index=True, width="stretch")
        return
    st.dataframe(styled_frame, hide_index=True, width="stretch")


def _render_overview(
    filtered_daily: pd.DataFrame,
    start_date: date,
    end_date: date,
    theme: dict[str, str],
) -> None:
    st.markdown("### Revenue and demand")
    st.caption("Monthly revenue and daily pickup volume for the selected period.")

    chart_columns = st.columns([1, 1.35], gap="large")
    revenue_by_month = (
        filtered_daily.assign(month=filtered_daily["date"].dt.to_period("M"))
        .groupby("month")["total_revenue"]
        .sum()
        .sort_index()
        .rename_axis("month")
        .reset_index()
    )
    revenue_by_month["month_label"] = revenue_by_month["month"].dt.strftime("%b %Y")
    with chart_columns[0]:
        with st.container(border=True):
            st.markdown("#### Monthly revenue")
            st.caption("Sum of daily-zone revenue, by calendar month.")
            revenue_figure = px.bar(
                revenue_by_month,
                x="month_label",
                y="total_revenue",
                color_discrete_sequence=[TAXI_YELLOW],
                labels={"month_label": "Month", "total_revenue": "Revenue (USD)"},
            )
            revenue_figure.update_traces(
                hovertemplate="%{x}<br>Revenue: $%{y:,.2f}<extra></extra>"
            )
            revenue_figure.update_yaxes(
                title_text="Revenue (USD)", tickprefix="$", tickformat=",.0f"
            )
            revenue_figure.update_xaxes(title_text="")
            _show_plot(revenue_figure, "monthly_revenue", theme)

    with chart_columns[1]:
        with st.container(border=True):
            st.markdown("#### Daily trips")
            st.caption("Pickup activity by day across the selected reporting period.")
            trips_by_date = filtered_daily.groupby("date")["total_trips"].sum()
            calendar = pd.date_range(start_date, end_date, freq="D")
            trend = (
                trips_by_date.reindex(calendar, fill_value=0)
                .rename_axis("date")
                .reset_index()
                .rename(columns={"total_trips": "trips"})
            )
            figure = px.line(
                trend,
                x="date",
                y="trips",
                markers=False,
                color_discrete_sequence=[theme["chart_secondary"]],
                labels={"date": "Pickup date", "trips": "Trips"},
            )
            figure.update_traces(
                line={"width": 2.5},
                hovertemplate="%{x|%b %d, %Y}<br>Trips: %{y:,.0f}<extra></extra>",
            )
            figure.update_yaxes(title_text="Trips", tickformat=",.0f")
            figure.update_xaxes(title_text="", tickformat="%b %d")
            _show_plot(figure, "daily_trips_trend", theme)


def _render_demand(
    filtered_hourly: pd.DataFrame,
    hours: pd.DataFrame,
    theme: dict[str, str],
) -> None:
    st.markdown("### Demand by hour")
    st.caption("All pickup trips are grouped by local pickup hour.")
    with st.container(border=True):
        trips_by_hour = (
            filtered_hourly.groupby("hour_key", as_index=False)["total_trips"]
            .sum()
            .rename(columns={"total_trips": "trips"})
        )
        hourly_chart = hours[["hour_key", "hour_label", "time_period"]].merge(
            trips_by_hour,
            on="hour_key",
            how="left",
            validate="one_to_one",
        )
        hourly_chart["trips"] = hourly_chart["trips"].fillna(0)
        figure = px.bar(
            hourly_chart,
            x="hour_label",
            y="trips",
            custom_data=["time_period"],
            color_discrete_sequence=[TAXI_YELLOW],
            labels={"hour_label": "Pickup hour", "trips": "Trips"},
        )
        figure.update_traces(
            hovertemplate=(
                "%{x}<br>Period: %{customdata[0]}<br>Trips: %{y:,.0f}<extra></extra>"
            )
        )
        figure.update_yaxes(title_text="Trips", tickformat=",.0f")
        figure.update_xaxes(title_text="Hour of day")
        _show_plot(figure, "hourly_demand", theme)


def _render_geography(
    filtered_daily: pd.DataFrame, theme: dict[str, str]
) -> None:
    st.markdown("### Pickup activity by geography")
    st.caption("Trip volume and revenue attributed to pickup boroughs and zones.")
    borough_trips = (
        filtered_daily.groupby("borough", as_index=False)["total_trips"]
        .sum()
        .sort_values("total_trips", ascending=True)
        .rename(columns={"total_trips": "trips"})
    )
    top_zones = (
        filtered_daily.groupby(
            ["location_id", "borough", "zone_name"], as_index=False
        )["total_trips"]
        .sum()
        .nlargest(10, "total_trips")
        .sort_values("total_trips")
    )
    top_zones["pickup_zone"] = top_zones["borough"] + " · " + top_zones["zone_name"]

    left, right = st.columns(2, gap="large")
    with left:
        with st.container(border=True):
            st.markdown("#### Trips by borough")
            borough_figure = px.bar(
                borough_trips,
                x="trips",
                y="borough",
                orientation="h",
                color_discrete_sequence=[TAXI_YELLOW],
                labels={"borough": "Borough", "trips": "Trips"},
            )
            borough_figure.update_traces(
                hovertemplate="%{y}<br>Trips: %{x:,.0f}<extra></extra>"
            )
            borough_figure.update_xaxes(title_text="Trips", tickformat=",.0f")
            borough_figure.update_yaxes(title_text="", showgrid=False)
            _show_plot(borough_figure, "borough_trips", theme)

    with right:
        with st.container(border=True):
            st.markdown("#### Top 10 pickup zones")
            zone_figure = px.bar(
                top_zones,
                x="total_trips",
                y="pickup_zone",
                orientation="h",
                color_discrete_sequence=[theme["chart_secondary"]],
                labels={"pickup_zone": "Pickup zone", "total_trips": "Trips"},
            )
            zone_figure.update_traces(
                hovertemplate="%{y}<br>Trips: %{x:,.0f}<extra></extra>"
            )
            zone_figure.update_xaxes(title_text="Trips", tickformat=",.0f")
            zone_figure.update_yaxes(title_text="", showgrid=False)
            _show_plot(zone_figure, "top_pickup_zones", theme)

    revenue_by_borough = (
        filtered_daily.groupby("borough", as_index=False)["total_revenue"]
        .sum()
        .sort_values("total_revenue", ascending=True)
    )
    with st.container(border=True):
        st.markdown("#### Revenue by borough")
        revenue_figure = px.bar(
            revenue_by_borough,
            x="total_revenue",
            y="borough",
            orientation="h",
            color_discrete_sequence=[TAXI_YELLOW],
            labels={"borough": "Borough", "total_revenue": "Revenue (USD)"},
        )
        revenue_figure.update_traces(
            hovertemplate="%{y}<br>Revenue: $%{x:,.2f}<extra></extra>"
        )
        revenue_figure.update_xaxes(
            title_text="Revenue (USD)", tickprefix="$", tickformat=",.0f"
        )
        revenue_figure.update_yaxes(title_text="", showgrid=False)
        _show_plot(revenue_figure, "revenue_by_borough", theme)


def _render_empty_state() -> None:
    st.markdown(
        dedent("""
        <div class="empty-state">
            <div class="empty-icon">∅</div>
            <h3>No matching taxi records</h3>
            <p>Adjust the date, borough, or pickup-zone filters to explore this view.</p>
        </div>
        """),
        unsafe_allow_html=True,
    )


def _render_header(title: str, subtitle: str, date_min: date, date_max: date) -> None:
    st.markdown(
        dedent(f"""
        <div class="page-heading">
            <div class="page-eyebrow">NYC YELLOW TAXI · ANALYTICS</div>
            <div class="page-title">{title}</div>
            <div class="page-subtitle">{subtitle}</div>
        </div>
        """),
        unsafe_allow_html=True,
    )
    st.caption(
        f"Source coverage: {date_min:%b %d, %Y} – {date_max:%b %d, %Y} · "
        "Local aggregated exports"
    )


def _render_kpi_cards(
    total_trips: int,
    total_revenue: float,
    average_revenue: float | None,
    average_duration: float | None,
    average_distance: float | None,
) -> None:
    cards = [
        ("Total trips", f"{total_trips:,}", "🚕", "Trips across the selected scope"),
        ("Total revenue", f"${total_revenue:,.2f}", "↗", "Additive daily-zone revenue"),
        (
            "Revenue per trip",
            f"${average_revenue:,.2f}" if average_revenue is not None else "N/A",
            "◉",
            "Filtered revenue ÷ filtered trips",
        ),
        (
            "Avg. trip duration",
            _format_weighted(average_duration, "min"),
            "◷",
            "Weighted estimate from rounded aggregates",
        ),
        (
            "Avg. trip distance",
            _format_weighted(average_distance, "mi"),
            "⌁",
            "Weighted estimate from rounded aggregates",
        ),
    ]
    html_cards = "".join(
        f'<div class="kpi-card"><div class="kpi-top">'
        f'<span class="kpi-label">{label}</span>'
        f'<span class="kpi-icon">{icon}</span></div>'
        f'<div class="kpi-value">{value}</div>'
        f'<div class="kpi-note">{note}</div></div>'
        for label, value, icon, note in cards
    )
    st.markdown(f'<div class="kpi-grid">{html_cards}</div>', unsafe_allow_html=True)


def _render_data_quality(
    daily: pd.DataFrame,
    hourly: pd.DataFrame,
    zones: pd.DataFrame,
    hours: pd.DataFrame,
) -> None:
    st.markdown("### Data integrity checks")
    st.caption(
        "Checks below are calculated from the complete loaded exports, independent of "
        "the active dashboard filters."
    )
    daily_by_zone = daily.groupby(["date_key", "location_id"])["total_trips"].sum()
    hourly_by_zone = hourly.groupby(["date_key", "location_id"])["total_trips"].sum()
    checks = [
        (
            "Daily fact grain",
            not daily.duplicated(["date_key", "location_id"]).any(),
            "One row per date and pickup zone",
        ),
        (
            "Hourly fact grain",
            not hourly.duplicated(["date_key", "hour_key", "location_id"]).any(),
            "One row per date, hour, and pickup zone",
        ),
        (
            "Dimension joins",
            daily[["date", "borough", "zone_name"]].notna().all().all()
            and hourly[
                ["date", "hour_label", "time_period", "borough", "zone_name"]
            ]
            .notna()
            .all()
            .all(),
            "Date, hour, and pickup-zone keys resolve",
        ),
        (
            "Daily / hourly reconciliation",
            daily_by_zone.sort_index().equals(hourly_by_zone.sort_index()),
            "Trip counts reconcile for each date and pickup zone",
        ),
    ]
    check_html = "".join(
        f'<div class="quality-check">'
        f'<span class="quality-dot {"passed" if passed else "failed"}"></span>'
        f'<div><div class="quality-title">{title}</div>'
        f'<div class="quality-description">{description}</div></div>'
        f'<span class="quality-status {"passed" if passed else "failed"}">'
        f'{"Passed" if passed else "Failed"}</span></div>'
        for title, passed, description in checks
    )
    st.markdown(f'<div class="quality-list">{check_html}</div>', unsafe_allow_html=True)

    source_start = daily["date"].min().date()
    source_end = daily["date"].max().date()
    full_trip_total = int(daily["total_trips"].sum())
    outside_window = ~daily["date"].between(
        pd.Timestamp(REPORT_START), pd.Timestamp(REPORT_END)
    )
    outside_trips = int(daily.loc[outside_window, "total_trips"].sum())
    missing_duration = int(daily["avg_trip_duration"].isna().sum())
    missing_distance = int(daily["avg_trip_distance"].isna().sum())
    metrics = st.columns(4)
    metrics[0].metric("Daily fact rows", f"{len(daily):,}")
    metrics[1].metric("Hourly fact rows", f"{len(hourly):,}")
    metrics[2].metric("All-export trips", f"{full_trip_total:,}")
    metrics[3].metric("Pickup zones", f"{len(zones):,}")

    if outside_trips:
        st.info(
            f"The exports contain {outside_trips:,} trips outside the default "
            "Jan–Sep 2026 period. Extend the date filter to include them."
        )
    else:
        st.success("All exported trips fall within the Jan–Sep 2026 reporting period.")

    info_left, info_right = st.columns(2, gap="large")
    with info_left:
        with st.container(border=True):
            st.markdown("#### Export coverage")
            st.write(
                f"**Pickup dates:** {source_start:%B %d, %Y} – {source_end:%B %d, %Y}"
            )
            st.write(
                f"**Dimensions:** {daily['date_key'].nunique():,} dates · "
                f"{len(zones):,} zones · {len(hours):,} hours"
            )
            st.write(f"**Trips outside Jan–Sep 2026:** {outside_trips:,}")
            st.write(
                f"**Missing source averages:** {missing_duration:,} duration · "
                f"{missing_distance:,} distance"
            )
            st.caption(
                "Missing duration or distance averages are excluded from the "
                "corresponding weighted KPI."
            )
    with info_right:
        with st.container(border=True):
            st.markdown("#### Metric definitions")
            st.markdown(
                """
                - Trips and revenue are **additive** and sum over filtered daily-zone rows.
                - Revenue per trip is total revenue divided by total trips.
                - Duration and distance are trip-weighted estimates from daily-zone
                  averages rounded to two decimal places.
                """
            )


def _render_about() -> None:
    st.markdown("### Project and data sources")
    st.caption(
        "A presentation layer over local, pre-aggregated NYC Yellow Taxi warehouse exports."
    )
    overview, source = st.columns([1.3, 1], gap="large")
    with overview:
        with st.container(border=True):
            st.markdown("#### Project objective")
            st.write(
                "Explore trip demand, revenue, pickup geography, and warehouse data "
                "quality through a consistent set of dashboard filters."
            )
            st.markdown("#### Data architecture")
            st.markdown(
                """
                ```text
                NYC TLC monthly files
                    → local Python / PySpark Bronze, Silver, and Gold pipeline
                    → warehouse facts and dimensions
                    → five pre-aggregated compressed CSV exports
                    → this Streamlit dashboard and Pandas analytics
                ```
                """
            )
            st.caption(
                "The local pipeline is orchestrated with Airflow and runs with Docker "
                "and PostgreSQL. This dashboard reads bundled CSV exports; it does not "
                "connect to that database, a live pipeline, or the separate Azure "
                "August-only implementation."
            )
    with source:
        with st.container(border=True):
            st.markdown("#### Warehouse model")
            st.markdown(
                """
                - **DimDate:** one row per calendar date.
                - **DimHour:** one row per pickup hour.
                - **DimZone:** one row per TLC pickup location.
                - **FactDailyZoneMetrics:** one row per date and pickup zone, with
                  trip, revenue, duration, and distance aggregates.
                - **FactHourlyDemand:** one row per date, hour, and pickup zone,
                  containing trip counts.
                """
            )
            st.markdown("#### Technology")
            st.write("Streamlit · Pandas · Plotly · Groq API (OpenAI-compatible SDK)")
    with st.container(border=True):
        st.markdown("#### Reporting scope and limitations")
        st.markdown(
            """
            The default reporting period is January–September 2026. Data is
            aggregated: trip-level averages cannot be reconstructed, so duration
            and distance KPIs are estimates weighted by trips using rounded
            daily-zone averages. Revenue analysis uses the daily-zone fact table;
            hourly facts contain trip counts only.
            """
        )


def _render_assistant_evidence(
    evidence: dict[str, Any],
    scope: str,
    key_suffix: str,
    theme: dict[str, str],
) -> None:
    with st.expander("Calculation and supporting data"):
        calculation = evidence.get("calculation")
        if calculation:
            st.markdown(f"**Calculation:** {calculation}")
        st.caption(f"Source: local aggregated warehouse exports · Scope: {scope}")

        monthly = evidence.get("monthly_revenue")
        if monthly:
            monthly_frame = pd.DataFrame(monthly)
            peak = evidence.get("highest_revenue_month")
            if peak:
                st.metric(
                    "Highest-revenue month",
                    f"{peak['month']} · ${peak['total_revenue']:,.2f}",
                )
            revenue_chart = px.bar(
                monthly_frame,
                x="month",
                y="total_revenue",
                color_discrete_sequence=[theme["accent"]],
                labels={"month": "Month", "total_revenue": "Revenue (USD)"},
            )
            revenue_chart.update_traces(
                hovertemplate="%{x}<br>Revenue: $%{y:,.2f}<extra></extra>"
            )
            revenue_chart.update_yaxes(
                title_text="Revenue (USD)", tickprefix="$", tickformat=",.0f"
            )
            revenue_chart.update_xaxes(title_text="")
            _show_plot(
                revenue_chart,
                f"assistant_monthly_revenue_{key_suffix}",
                theme,
            )
            _render_dataframe(monthly_frame, theme)
            return

        table_keys = (
            ("ranking", "Ranking"),
            ("top_zones", "Top pickup zones"),
            ("hourly_counts", "Hourly demand"),
            ("busiest_hours", "Busiest hours"),
            ("busiest_dates", "Busiest dates"),
            ("comparison", "Comparison"),
        )
        rendered_keys: set[str] = set()
        for key, title in table_keys:
            records = evidence.get(key)
            if isinstance(records, list) and records:
                st.markdown(f"**{title}**")
                _render_dataframe(pd.DataFrame(records), theme)
                rendered_keys.add(key)

        if "definitions" in evidence:
            definitions = [
                {"Metric": name.replace("_", " ").title(), "Definition": definition}
                for name, definition in evidence["definitions"].items()
            ]
            _render_dataframe(pd.DataFrame(definitions), theme)

        if "tables" in evidence:
            table_rows = [
                {
                    "Table": table["name"],
                    "Grain": table["grain"],
                    "Columns": ", ".join(table["columns"]),
                }
                for table in evidence["tables"]
            ]
            _render_dataframe(pd.DataFrame(table_rows), theme)
            st.markdown("**Relationships**")
            for relationship in evidence.get("relationships", []):
                st.markdown(f"- `{relationship}`")

        if not rendered_keys and "definitions" not in evidence and "tables" not in evidence:
            scalar_values: dict[str, str] = {}
            for key, value in evidence.items():
                if key in {"status", "calculation", "message", "operation"}:
                    continue
                label = key.replace("_", " ").capitalize()
                if isinstance(value, dict):
                    scalar_values.update(
                        {
                            f"{label} · {nested_key.replace('_', ' ')}": str(nested_value)
                            for nested_key, nested_value in value.items()
                        }
                    )
                elif isinstance(value, list):
                    scalar_values[label] = ", ".join(str(item) for item in value)
                else:
                    scalar_values[label] = str(value)
            if scalar_values:
                _render_dataframe(
                    pd.DataFrame(
                        [
                            {"Check / measure": key, "Result": value}
                            for key, value in scalar_values.items()
                        ]
                    ),
                    theme,
                )
            if evidence.get("message"):
                st.info(evidence["message"])


def _render_assistant(
    filtered_daily: pd.DataFrame,
    filtered_hourly: pd.DataFrame,
    daily: pd.DataFrame,
    hourly: pd.DataFrame,
    zones: pd.DataFrame,
    hours: pd.DataFrame,
    scope: str,
    theme: dict[str, str],
) -> None:
    st.markdown("### Ask your warehouse")
    st.caption(
        "Get concise answers from verified results in the local NYC Taxi exports. "
        "Analytics use your current date, borough, and pickup-zone filters."
    )
    api_key = _get_groq_api_key()
    if not api_key:
        st.info(
            "The assistant is not configured. Set GROQ_API_KEY in "
            "dashboard/.env or Streamlit Community Cloud secrets. The dashboard "
            "remains available without it."
        )

    if "ai_assistant_messages" not in st.session_state:
        st.session_state["ai_assistant_messages"] = []
    messages = st.session_state["ai_assistant_messages"]
    action_col, scope_col = st.columns([1, 3])
    with action_col:
        if st.button("Clear conversation", width="stretch"):
            st.session_state["ai_assistant_messages"] = []
            messages = st.session_state["ai_assistant_messages"]
    with scope_col:
        st.caption(f"Current analysis scope: {scope}")

    prompts = [
        "What is the total number of trips?",
        "Which pickup zone has the highest trip volume?",
        "What is the busiest pickup hour?",
        "Show me the revenue by month.",
        "Which borough generates the most revenue?",
        "Give me a data quality summary.",
    ]
    if not messages:
        st.markdown("#### Suggested questions")
        prompt_columns = st.columns(2, gap="small")
        selected_prompt = None
        for index, prompt in enumerate(prompts):
            if prompt_columns[index % 2].button(
                prompt, key=f"assistant_prompt_{index}", width="stretch"
            ):
                selected_prompt = prompt
        st.session_state["ai_assistant_messages"] = messages
    else:
        selected_prompt = None

    for index, message in enumerate(st.session_state["ai_assistant_messages"]):
        with st.chat_message(
            message["role"],
            avatar="🚕" if message["role"] == "assistant" else "🙂",
        ):
            st.markdown(message["content"])
            if message.get("evidence") is not None:
                _render_assistant_evidence(
                    message["evidence"],
                    message.get("scope", scope),
                    f"history_{index}",
                    theme,
                )

    question = selected_prompt or st.chat_input(
        "Ask about trips, revenue, trends, or warehouse quality"
    )
    if not question or not question.strip():
        return

    question = question.strip()
    st.session_state["ai_assistant_messages"].append(
        {"role": "user", "content": question}
    )
    with st.chat_message("user", avatar="🙂"):
        st.markdown(question)

    evidence = None
    if len(question) > 1200:
        answer = "Please keep questions under 1,200 characters."
    elif not api_key:
        answer = (
            "I can't query Groq until GROQ_API_KEY is configured. Add it to "
            "dashboard/.env locally or Streamlit Community Cloud secrets."
        )
    else:
        model = _get_groq_model()
        conversation = st.session_state["ai_assistant_messages"][:-1]
        client = _create_groq_client(api_key)
        try:
            with st.spinner("Checking the warehouse data..."):
                answer, evidence = ask_warehouse_assistant(
                    client=client,
                    model=model,
                    question=question,
                    daily=filtered_daily,
                    hourly=filtered_hourly,
                    zones=zones,
                    hours=hours,
                    scope=scope,
                    history=conversation,
                    full_daily=daily,
                    full_hourly=hourly,
                )
        except AuthenticationError:
            answer = "Groq rejected the credentials. Check GROQ_API_KEY and try again."
        except RateLimitError:
            answer = "The Groq API rate limit was reached. Please try again later."
        except APIConnectionError:
            answer = "The Groq API could not be reached. Check the network and try again."
        except APIError as exc:
            answer = (
                f"The Groq API request failed ({type(exc).__name__}). "
                "Please try again later."
            )
        except AssistantError as exc:
            answer = str(exc)

    st.session_state["ai_assistant_messages"].append(
        {
            "role": "assistant",
            "content": answer,
            "evidence": evidence,
            "scope": scope,
        }
    )
    with st.chat_message("assistant", avatar="🚕"):
        st.markdown(answer)
        if evidence is not None:
            _render_assistant_evidence(
                evidence,
                scope,
                f"latest_{len(st.session_state['ai_assistant_messages'])}",
                theme,
            )
def _get_groq_api_key() -> str | None:
    api_key = os.getenv("GROQ_API_KEY", "").strip()
    if api_key:
        return api_key
    try:
        secret = st.secrets.get("GROQ_API_KEY")
    except StreamlitSecretNotFoundError:
        return None
    return secret.strip() if isinstance(secret, str) and secret.strip() else None


def _create_groq_client(api_key: str) -> OpenAI:
    return OpenAI(
        api_key=api_key,
        base_url="https://api.groq.com/openai/v1",
        timeout=30.0,
    )


def _get_groq_model() -> str:
    return (
        os.getenv("GROQ_MODEL", "openai/gpt-oss-120b").strip()
        or "openai/gpt-oss-120b"
    )


def main() -> None:
    st.set_page_config(
        page_title="NYC Taxi Analytics",
        page_icon="🚕",
        layout="wide",
        initial_sidebar_state="expanded",
    )
    st.session_state.setdefault("dark_mode", True)
    theme = THEME_CONFIG["dark" if st.session_state["dark_mode"] else "light"]
    css_theme_variables = {
        "app-bg": theme["background"],
        "sidebar-bg": theme["sidebar"],
        "card-bg": theme["card"],
        "accent": theme["accent"],
        "main-text": theme["text"],
        "secondary-text": theme["secondary_text"],
        "border-color": theme["border"],
        "success-color": theme["success"],
        "error-color": theme["error"],
        "grid-color": theme["grid"],
        "accent-soft": theme["accent_soft"],
        "accent-text": theme["accent_text"],
        "color-scheme": theme["color_scheme"],
    }
    st.markdown(
        "<style>:root {\n"
        + "\n".join(
            f"    --{name}: {value};"
            for name, value in css_theme_variables.items()
        )
        + "\n}</style>",
        unsafe_allow_html=True,
    )
    st.markdown(
        """
        <style>
        :root {
            color-scheme: var(--color-scheme);
        }
        html, body, .stApp {
            background: var(--app-bg);
            color: var(--main-text);
        }
        [data-testid="stAppViewContainer"],
        [data-testid="stMain"] {
            background: var(--app-bg);
        }
        [data-testid="stSidebar"] {
            background: var(--sidebar-bg);
            border-right: 1px solid var(--border-color);
        }
        [data-testid="stHeader"] {
            background: var(--app-bg);
        }
        .stApp h1, .stApp h2, .stApp h3, .stApp h4 {
            color: var(--main-text);
            letter-spacing: -0.025em;
        }
        .stApp p, .stApp li, .stApp label,
        .stApp [data-testid="stCaptionContainer"],
        .stApp [data-testid="stMarkdownContainer"] {
            color: var(--main-text);
        }
        .stApp [data-testid="stCaptionContainer"] {
            color: var(--secondary-text);
        }
        .stApp [data-testid="stMetricLabel"],
        .stApp [data-testid="stMetricDelta"] {
            color: var(--secondary-text);
        }
        [data-testid="stExpander"] {
            background: var(--card-bg);
            border-color: var(--border-color);
        }
        [data-testid="stExpander"] summary,
        [data-testid="stExpander"] summary p {
            color: var(--main-text);
        }
        [data-testid="stChatMessage"] {
            background: var(--card-bg);
            border: 1px solid var(--border-color);
            border-radius: 12px;
        }
        [data-testid="stDataFrame"] {
            border: 1px solid var(--border-color);
            border-radius: 10px;
        }
        [data-testid="stAlert"] {
            background: var(--card-bg);
            border-color: var(--border-color);
            color: var(--main-text);
        }
        .stApp button {
            background-color: var(--card-bg);
            color: var(--main-text);
            border-color: var(--border-color);
        }
        .stApp button:hover {
            background-color: var(--accent-soft);
            color: var(--main-text);
            border-color: var(--accent);
        }
        [data-testid="stChatInput"] textarea {
            background-color: var(--card-bg);
            color: var(--main-text);
            border-color: var(--border-color);
        }
        .stApp [data-baseweb="select"] > div,
        .stApp [data-baseweb="input"] > div,
        .stApp [data-baseweb="textarea"] > div,
        .stApp input, .stApp textarea {
            background-color: var(--card-bg);
            color: var(--main-text);
            border-color: var(--border-color);
        }
        .stApp [data-baseweb="tag"] {
            background-color: var(--accent-soft);
            color: var(--main-text);
        }
        .stApp [data-baseweb="popover"],
        .stApp [data-baseweb="menu"] {
            background-color: var(--card-bg);
            color: var(--main-text);
            border-color: var(--border-color);
        }
        .brand-lockup {
            border: 1px solid var(--border-color);
            border-radius: 14px;
            background: var(--card-bg);
            padding: 16px;
            margin: 4px 0 18px;
        }
        .brand-title {
            color: var(--main-text);
            font-size: 1.12rem;
            font-weight: 750;
            letter-spacing: -0.02em;
        }
        .brand-title span {
            border-bottom: 3px solid var(--accent);
        }
        .brand-caption {
            color: var(--secondary-text);
            font-size: 0.78rem;
            margin-top: 3px;
        }
        .page-heading { margin: 0 0 0.35rem; }
        .page-eyebrow {
            color: var(--accent-text);
            font-size: 0.72rem;
            font-weight: 750;
            letter-spacing: 0.12em;
            margin-bottom: 0.35rem;
        }
        .page-title {
            color: var(--main-text);
            font-size: clamp(1.7rem, 3vw, 2.25rem);
            font-weight: 730;
            letter-spacing: -0.045em;
            line-height: 1.2;
        }
        .page-subtitle {
            color: var(--secondary-text);
            font-size: 0.98rem;
            margin-top: 0.4rem;
        }
        .kpi-grid {
            display: grid;
            grid-template-columns: repeat(5, minmax(0, 1fr));
            gap: 0.85rem;
            margin: 1.1rem 0 1.4rem;
        }
        .kpi-card {
            background: var(--card-bg);
            border: 1px solid var(--border-color);
            border-top: 3px solid var(--accent);
            border-radius: 13px;
            min-width: 0;
            padding: 15px 16px 14px;
        }
        .kpi-top {
            align-items: center;
            display: flex;
            justify-content: space-between;
            gap: 0.5rem;
        }
        .kpi-label {
            color: var(--secondary-text);
            font-size: 0.78rem;
            font-weight: 620;
        }
        .kpi-icon {
            align-items: center;
            background: var(--accent-soft);
            border-radius: 8px;
            color: var(--accent-text);
            display: inline-flex;
            font-size: 1rem;
            height: 30px;
            justify-content: center;
            width: 30px;
        }
        .kpi-value {
            color: var(--main-text);
            font-size: clamp(1.15rem, 1.8vw, 1.55rem);
            font-weight: 740;
            letter-spacing: -0.035em;
            margin-top: 0.8rem;
            overflow-wrap: anywhere;
        }
        .kpi-note {
            color: var(--secondary-text);
            font-size: 0.7rem;
            line-height: 1.4;
            margin-top: 0.4rem;
        }
        .quality-list {
            background: var(--card-bg);
            border: 1px solid var(--border-color);
            border-radius: 13px;
            margin: 0.8rem 0 1.2rem;
            overflow: hidden;
        }
        .quality-check {
            align-items: center;
            border-bottom: 1px solid var(--border-color);
            display: flex;
            gap: 0.75rem;
            padding: 13px 16px;
        }
        .quality-check:last-child { border-bottom: 0; }
        .quality-dot {
            border-radius: 50%;
            flex: 0 0 9px;
            height: 9px;
            width: 9px;
        }
        .quality-dot.passed { background: var(--success-color); }
        .quality-dot.failed { background: var(--error-color); }
        .quality-title { color: var(--main-text); font-size: 0.88rem; font-weight: 650; }
        .quality-description { color: var(--secondary-text); font-size: 0.75rem; }
        .quality-status {
            font-size: 0.75rem;
            font-weight: 700;
            margin-left: auto;
        }
        .quality-status.passed { color: var(--success-color); }
        .quality-status.failed { color: var(--error-color); }
        .empty-state {
            background: var(--card-bg);
            border: 1px dashed var(--border-color);
            border-radius: 14px;
            margin: 1.25rem 0;
            padding: 2rem 1rem;
            text-align: center;
        }
        .empty-icon { color: var(--accent-text); font-size: 1.8rem; }
        .empty-state h3 { font-size: 1.15rem; margin: 0.5rem 0 0.25rem; }
        .empty-state p { color: var(--secondary-text); margin: 0; }
        @media (max-width: 1050px) {
            .kpi-grid { grid-template-columns: repeat(3, minmax(0, 1fr)); }
        }
        @media (max-width: 650px) {
            .kpi-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 0.6rem; }
            .kpi-card { padding: 12px; }
            .kpi-note { font-size: 0.66rem; }
            .quality-check { align-items: flex-start; }
            .quality-status { white-space: nowrap; }
        }
        </style>
        """,
        unsafe_allow_html=True,
    )

    try:
        daily, hourly, zones, hours = load_data()
    except DashboardDataError as exc:
        st.error(f"Dashboard data validation failed: {exc}")
        st.stop()

    st.sidebar.markdown(
        dedent("""
        <div class="brand-lockup">
            <div class="brand-title">NYC <span>TAXI</span></div>
            <div class="brand-caption">Analytics workspace</div>
        </div>
        """),
        unsafe_allow_html=True,
    )
    st.sidebar.toggle(
        "Dark mode",
        key="dark_mode",
        help="Switch between the dark and light dashboard themes.",
    )
    pages = ("Dashboard", "AI Assistant", "Data Quality", "About / Data Sources")
    page = st.sidebar.radio(
        "Workspace navigation",
        pages,
        key="dashboard_page",
        label_visibility="collapsed",
    )
    st.sidebar.divider()
    st.sidebar.markdown("#### Filters")

    date_min = daily["date"].min().date()
    date_max = daily["date"].max().date()
    default_start = max(date_min, REPORT_START)
    default_end = min(date_max, REPORT_END)
    if default_start > default_end:
        default_start, default_end = date_min, date_max

    if st.sidebar.button("Reset filters", width="stretch"):
        for key in (
            "date_filter",
            "borough_filter",
            "zone_filter",
            "all_zones_filter",
        ):
            st.session_state.pop(key, None)
        st.rerun()

    with st.sidebar.expander("Date, borough, and pickup zone", expanded=True):
        date_range = st.date_input(
            "Pickup date range",
            value=(default_start, default_end),
            min_value=date_min,
            max_value=date_max,
            key="date_filter",
        )
        borough_options = sorted(zones["borough"].dropna().unique().tolist())
        st.multiselect(
            "Borough",
            options=borough_options,
            default=borough_options,
            key="borough_filter",
            on_change=_reset_zones_for_borough_change,
            args=(zones,),
        )
        selected_boroughs = st.session_state.get("borough_filter", [])
        zone_options = zones.loc[
            zones["borough"].isin(selected_boroughs), "location_id"
        ].astype(int).tolist()
        if "all_zones_filter" not in st.session_state:
            st.session_state["all_zones_filter"] = True
        all_zones = st.checkbox("All pickup zones", key="all_zones_filter")
        if all_zones:
            selected_zone_ids = zone_options
        else:
            if "zone_filter" in st.session_state:
                st.session_state["zone_filter"] = [
                    location_id
                    for location_id in st.session_state["zone_filter"]
                    if location_id in zone_options
                ]
            else:
                st.session_state["zone_filter"] = []
            zone_labels = zones.set_index("location_id").apply(
                lambda row: f"{row['zone_name']} · {row['borough']} · Zone {row.name}",
                axis=1,
            ).to_dict()
            st.multiselect(
                "Pickup zone",
                options=zone_options,
                format_func=lambda location_id: zone_labels.get(
                    location_id, str(location_id)
                ),
                key="zone_filter",
            )
            selected_zone_ids = st.session_state.get("zone_filter", [])
            st.caption("Changing boroughs returns pickup zones to the all-zones setting.")
        st.caption(
            f"Available data: {date_min:%b %d, %Y} – {date_max:%b %d, %Y}"
        )

    if isinstance(date_range, (tuple, list)) and len(date_range) == 2:
        start_date, end_date = date_range
    elif isinstance(date_range, date):
        start_date = end_date = date_range
    else:
        start_date, end_date = default_start, default_end

    date_mask = daily["date"].between(
        pd.Timestamp(start_date), pd.Timestamp(end_date)
    )
    filtered_daily = daily.loc[
        date_mask
        & daily["borough"].isin(selected_boroughs)
        & daily["location_id"].isin(selected_zone_ids)
    ].copy()
    hourly_mask = hourly["date"].between(
        pd.Timestamp(start_date), pd.Timestamp(end_date)
    )
    filtered_hourly = hourly.loc[
        hourly_mask
        & hourly["borough"].isin(selected_boroughs)
        & hourly["location_id"].isin(selected_zone_ids)
    ].copy()

    scope = (
        f"dates {start_date.isoformat()} through {end_date.isoformat()}; "
        f"boroughs {', '.join(selected_boroughs) or 'none'}; "
        f"{len(selected_zone_ids)} pickup zones selected"
    )
    page_content = {
        "Dashboard": (
            "Executive overview",
            "Trip performance, revenue, and demand across the selected reporting scope.",
        ),
        "AI Assistant": (
            "AI warehouse assistant",
            "Ask natural-language questions about verified trip and revenue metrics.",
        ),
        "Data Quality": (
            "Data quality",
            "Validation and reconciliation results for the complete packaged exports.",
        ),
        "About / Data Sources": (
            "About this project",
            "Understand the local data pipeline, warehouse model, and dashboard limits.",
        ),
    }
    title, subtitle = page_content[page]
    _render_header(title, subtitle, date_min, date_max)

    if page in {"Dashboard", "AI Assistant"}:
        st.caption(
            f"Active filters · {start_date:%b %d, %Y} – {end_date:%b %d, %Y} · "
            f"{len(selected_boroughs)} boroughs · {len(selected_zone_ids)} pickup zones"
        )

    if page == "Dashboard":
        dashboard_view = st.radio(
            "Dashboard view",
            ("Overview", "Demand", "Geography"),
            horizontal=True,
            key="dashboard_view",
            label_visibility="collapsed",
        )
        selected_view_is_empty = (
            filtered_hourly.empty
            if dashboard_view == "Demand"
            else filtered_daily.empty
        )
        if selected_view_is_empty:
            _render_empty_state()
        else:
            total_trips = int(filtered_daily["total_trips"].sum())
            total_revenue = float(filtered_daily["total_revenue"].sum())
            average_revenue = total_revenue / total_trips if total_trips else None
            average_duration = weighted_average(
                filtered_daily["avg_trip_duration"], filtered_daily["total_trips"]
            )
            average_distance = weighted_average(
                filtered_daily["avg_trip_distance"], filtered_daily["total_trips"]
            )
            if dashboard_view == "Overview":
                _render_kpi_cards(
                    total_trips,
                    total_revenue,
                    average_revenue,
                    average_duration,
                    average_distance,
                )
                _render_overview(filtered_daily, start_date, end_date, theme)
            elif dashboard_view == "Demand":
                _render_demand(filtered_hourly, hours, theme)
            else:
                _render_geography(filtered_daily, theme)

            with st.expander("View filtered daily-zone records"):
                display_columns = [
                    "date",
                    "borough",
                    "zone_name",
                    "total_trips",
                    "total_revenue",
                    "avg_trip_duration",
                    "avg_trip_distance",
                ]
                _render_dataframe(
                    filtered_daily[display_columns].sort_values(
                        ["date", "total_trips"], ascending=[False, False]
                    ),
                    theme,
                )
                st.download_button(
                    "Download filtered data",
                    data=filtered_daily[display_columns]
                    .to_csv(index=False)
                    .encode("utf-8"),
                    file_name="nyc_taxi_filtered_daily_zone_metrics.csv",
                    mime="text/csv",
                )

        st.caption(
            "Trips and revenue are additive. Duration and distance are trip-weighted "
            "estimates from rounded daily-zone averages."
        )
    elif page == "AI Assistant":
        _render_assistant(
            filtered_daily,
            filtered_hourly,
            daily,
            hourly,
            zones,
            hours,
            scope,
            theme,
        )
    elif page == "Data Quality":
        _render_data_quality(daily, hourly, zones, hours)
    else:
        _render_about()

    st.divider()
    st.caption(
        "NYC Taxi Analytics · Local aggregated Gold exports · January–September 2026"
    )


if __name__ == "__main__":
    main()
