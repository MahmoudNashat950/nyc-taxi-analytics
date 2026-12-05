from datetime import date
import os
from pathlib import Path
from typing import Final

import pandas as pd
import plotly.express as px
import plotly.graph_objects as go
import streamlit as st
from dotenv import load_dotenv
from openai import APIConnectionError, APIError, AuthenticationError, OpenAI, RateLimitError
from streamlit.errors import StreamlitSecretNotFoundError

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
    boroughs = st.session_state.get("borough_filter", [])
    location_ids = zones.loc[
        zones["borough"].isin(boroughs), "location_id"
    ].astype(int)
    st.session_state["zone_filter"] = location_ids.tolist()


def _style_figure(figure: go.Figure, height: int = 360) -> go.Figure:
    figure.update_layout(
        template="plotly_white",
        height=height,
        margin={"l": 12, "r": 12, "t": 28, "b": 12},
        paper_bgcolor="white",
        plot_bgcolor="white",
        font={"family": "Inter, Segoe UI, sans-serif", "color": NAVY, "size": 12},
        hoverlabel={"bgcolor": NAVY, "font_color": "white"},
        legend={"orientation": "h", "yanchor": "bottom", "y": 1.02, "x": 0},
    )
    figure.update_xaxes(showgrid=False, linecolor="#D9E1E8", zeroline=False)
    figure.update_yaxes(
        showgrid=True,
        gridcolor="#E9EEF3",
        linecolor="#D9E1E8",
        zeroline=False,
        tickformat=",.0f",
    )
    return figure


def _show_plot(figure: go.Figure, key: str) -> None:
    st.plotly_chart(
        _style_figure(figure),
        width="stretch",
        config={"displayModeBar": False, "responsive": True},
        key=key,
    )


def _render_overview(
    filtered_daily: pd.DataFrame,
    start_date: date,
    end_date: date,
) -> None:
    st.subheader("Daily trips")
    trips_by_date = filtered_daily.groupby("date")["total_trips"].sum()
    calendar = pd.date_range(start_date, end_date, freq="D")
    trend = trips_by_date.reindex(calendar, fill_value=0).rename_axis("date").reset_index()
    trend = trend.rename(columns={"total_trips": "trips"})

    figure = px.line(
        trend,
        x="date",
        y="trips",
        markers=False,
        color_discrete_sequence=[NAVY],
        labels={"date": "Pickup date", "trips": "Trips"},
        custom_data=["trips"],
    )
    figure.update_traces(
        line={"width": 2.5},
        hovertemplate="%{x|%b %d, %Y}<br>Trips: %{y:,.0f}<extra></extra>",
    )
    figure.update_yaxes(title_text="Trips", tickformat=",.0f")
    figure.update_xaxes(title_text="Pickup date", tickformat="%b %d")
    _show_plot(figure, "daily_trips_trend")


def _render_demand(filtered_hourly: pd.DataFrame, hours: pd.DataFrame) -> None:
    st.subheader("Hourly pickup demand")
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
    _show_plot(figure, "hourly_demand")


def _render_geography(filtered_daily: pd.DataFrame) -> None:
    st.subheader("Pickup activity by geography")
    borough_trips = (
        filtered_daily.groupby("borough", as_index=False)["total_trips"]
        .sum()
        .sort_values("total_trips", ascending=False)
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

    left, right = st.columns(2)
    with left:
        st.markdown("#### Trips by borough")
        borough_figure = px.bar(
            borough_trips,
            x="borough",
            y="trips",
            color_discrete_sequence=[TAXI_YELLOW],
            labels={"borough": "Borough", "trips": "Trips"},
        )
        borough_figure.update_traces(
            hovertemplate="%{x}<br>Trips: %{y:,.0f}<extra></extra>"
        )
        borough_figure.update_yaxes(title_text="Trips", tickformat=",.0f")
        borough_figure.update_xaxes(title_text="Borough")
        _show_plot(borough_figure, "borough_trips")

    with right:
        st.markdown("#### Top 10 pickup zones")
        zone_figure = px.bar(
            top_zones,
            x="total_trips",
            y="pickup_zone",
            orientation="h",
            color_discrete_sequence=[NAVY],
            labels={"pickup_zone": "Pickup zone", "total_trips": "Trips"},
        )
        zone_figure.update_traces(
            hovertemplate="%{y}<br>Trips: %{x:,.0f}<extra></extra>"
        )
        zone_figure.update_xaxes(title_text="Trips", tickformat=",.0f")
        zone_figure.update_yaxes(title_text="")
        _show_plot(zone_figure, "top_pickup_zones")

    revenue_by_borough = (
        filtered_daily.groupby("borough", as_index=False)["total_revenue"]
        .sum()
        .sort_values("total_revenue", ascending=True)
    )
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
    revenue_figure.update_xaxes(title_text="Revenue (USD)", tickprefix="$", tickformat=",.0f")
    revenue_figure.update_yaxes(title_text="")
    _show_plot(revenue_figure, "revenue_by_borough")


def _render_data_quality(
    daily: pd.DataFrame,
    hourly: pd.DataFrame,
    zones: pd.DataFrame,
    hours: pd.DataFrame,
) -> None:
    st.subheader("Data quality and metric definitions")
    source_start = daily["date"].min().date()
    source_end = daily["date"].max().date()
    full_trip_total = int(daily["total_trips"].sum())
    outside_window = ~daily["date"].between(
        pd.Timestamp(REPORT_START), pd.Timestamp(REPORT_END)
    )
    outside_trips = int(daily.loc[outside_window, "total_trips"].sum())

    metrics = st.columns(4)
    metrics[0].metric("Daily fact rows", f"{len(daily):,}")
    metrics[1].metric("Hourly fact rows", f"{len(hourly):,}")
    metrics[2].metric("All-export trips", f"{full_trip_total:,}")
    metrics[3].metric("Trips outside Jan–Sep", f"{outside_trips:,}")

    st.write(
        f"Fact date coverage: **{source_start:%b %d, %Y} – {source_end:%b %d, %Y}**. "
        f"Dimensions: {daily['date_key'].nunique():,} dates, {len(zones):,} zones, "
        f"and {len(hours):,} hours."
    )
    if outside_trips:
        st.info(
            f"The source exports include {outside_trips:,} trips outside the "
            "Jan 1–Sep 30, 2026 reporting window. The default filters exclude them; "
            "extend the date range to include all exported dates."
        )
    else:
        st.success("All exported trips fall within the Jan–Sep 2026 reporting window.")

    st.markdown(
        """
        - **Additive:** trips and total revenue are summed across the selected dates and zones.
        - **Average revenue per trip:** selected total revenue divided by selected total trips.
        - **Duration and distance:** weighted by trip count from daily-zone averages. Those
          source averages are rounded to two decimals, so these two dashboard KPIs are
          weighted estimates rather than exact trip-level averages.
        - **Integrity:** daily and hourly counts reconcile by date and pickup zone; dimension
          joins are many-to-one and fact grains are unique.
        """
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


def _render_assistant(
    filtered_daily: pd.DataFrame,
    filtered_hourly: pd.DataFrame,
    daily: pd.DataFrame,
    hourly: pd.DataFrame,
    zones: pd.DataFrame,
    hours: pd.DataFrame,
    scope: str,
) -> None:
    st.subheader("AI Assistant")
    st.caption(
        "Ask about trips, revenue, pickup geography, trends, KPIs, data quality, or the "
        "warehouse schema. Analytical answers use the current dashboard filters."
    )
    api_key = _get_groq_api_key()
    if not api_key:
        st.info(
            "The AI Assistant is not configured. Set GROQ_API_KEY in "
            "dashboard/.env or the Streamlit Community Cloud secrets, then restart "
            "the app. The dashboard remains available without it."
        )

    if "ai_assistant_messages" not in st.session_state:
        st.session_state["ai_assistant_messages"] = []
    if st.button("Clear conversation"):
        st.session_state["ai_assistant_messages"] = []

    for message in st.session_state["ai_assistant_messages"]:
        with st.chat_message(message["role"]):
            st.markdown(message["content"])
            if message.get("evidence") is not None:
                with st.expander("Calculation and warehouse evidence"):
                    st.json(message["evidence"])

    question = st.chat_input("Ask a question about the NYC Taxi warehouse")
    if not question or not question.strip():
        return

    question = question.strip()
    st.session_state["ai_assistant_messages"].append(
        {"role": "user", "content": question}
    )
    with st.chat_message("user"):
        st.markdown(question)

    evidence = None
    if len(question) > 1200:
        answer = "Please keep questions under 1,200 characters."
    elif not api_key:
        answer = (
            "I can't query the AI service until GROQ_API_KEY is configured. "
            "Add it to dashboard/.env locally or Streamlit Community Cloud secrets."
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
        {"role": "assistant", "content": answer, "evidence": evidence}
    )
    with st.chat_message("assistant"):
        st.markdown(answer)
        if evidence is not None:
            with st.expander("Calculation and warehouse evidence"):
                st.json(evidence)


def main() -> None:
    st.set_page_config(
        page_title="NYC Taxi Analytics",
        page_icon="🚕",
        layout="wide",
        initial_sidebar_state="auto",
    )
    st.markdown(
        """
        <style>
        :root { --taxi-yellow: #F4C542; --taxi-navy: #142D4E; }
        .block-container { max-width: 1440px; padding-top: 1.6rem; padding-bottom: 2rem; }
        h1, h2, h3 { color: var(--taxi-navy); letter-spacing: -0.02em; }
        [data-testid="stMetric"] {
            background: #FFFFFF; border: 1px solid #E5EAF0;
            border-top: 4px solid var(--taxi-yellow); border-radius: 10px;
            padding: 14px 16px;
        }
        [data-testid="stMetricLabel"] { color: #64748B; font-size: 0.88rem; }
        [data-testid="stMetricValue"] { color: var(--taxi-navy); font-size: 1.55rem; }
        [data-testid="stSidebar"] { background: #F6F8FA; }
        </style>
        """,
        unsafe_allow_html=True,
    )

    try:
        daily, hourly, zones, hours = load_data()
    except DashboardDataError as exc:
        st.error(f"Dashboard data validation failed: {exc}")
        st.stop()

    st.title("NYC Taxi Analytics")
    st.caption(
        "Yellow Taxi performance · Local pipeline · January–September 2026 reporting window"
    )

    date_min = daily["date"].min().date()
    date_max = daily["date"].max().date()
    default_start = max(date_min, REPORT_START)
    default_end = min(date_max, REPORT_END)
    if default_start > default_end:
        default_start, default_end = date_min, date_max

    st.sidebar.header("Dashboard controls")
    if st.sidebar.button("Reset filters", width="stretch"):
        for key in ("dashboard_section", "date_filter", "borough_filter", "zone_filter"):
            st.session_state.pop(key, None)
        st.rerun()

    st.sidebar.radio(
        "Section",
        ("Overview", "Demand", "Geography", "Data quality", "AI Assistant"),
        key="dashboard_section",
    )
    date_range = st.sidebar.date_input(
        "Pickup date range",
        value=(default_start, default_end),
        min_value=date_min,
        max_value=date_max,
        key="date_filter",
    )
    if isinstance(date_range, (tuple, list)) and len(date_range) == 2:
        start_date, end_date = date_range
    elif isinstance(date_range, date):
        start_date = end_date = date_range
    else:
        start_date, end_date = default_start, default_end

    borough_options = sorted(zones["borough"].dropna().unique().tolist())
    st.sidebar.multiselect(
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
    if "zone_filter" in st.session_state:
        st.session_state["zone_filter"] = [
            location_id
            for location_id in st.session_state["zone_filter"]
            if location_id in zone_options
        ]
    else:
        st.session_state["zone_filter"] = zone_options
    zone_labels = zones.set_index("location_id").apply(
        lambda row: f"{row['zone_name']} · {row['borough']} · Zone {row.name}",
        axis=1,
    ).to_dict()
    st.sidebar.multiselect(
        "Pickup zone",
        options=zone_options,
        format_func=lambda location_id: zone_labels.get(location_id, str(location_id)),
        key="zone_filter",
    )
    selected_zone_ids = st.session_state.get("zone_filter", [])
    st.sidebar.caption(
        f"Source date coverage: {date_min:%b %d, %Y} – {date_max:%b %d, %Y}"
    )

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

    section = st.session_state["dashboard_section"]
    scope = (
        f"dates {start_date.isoformat()} through {end_date.isoformat()}; "
        f"boroughs {', '.join(selected_boroughs) or 'none'}; "
        f"{len(selected_zone_ids)} pickup zones selected"
    )
    if filtered_daily.empty or filtered_hourly.empty:
        st.info("No records match these filters. Choose a wider date range or more zones.")
        if section == "AI Assistant":
            _render_assistant(
                filtered_daily,
                filtered_hourly,
                daily,
                hourly,
                zones,
                hours,
                scope,
            )
        return

    total_trips = int(filtered_daily["total_trips"].sum())
    total_revenue = float(filtered_daily["total_revenue"].sum())
    average_revenue = total_revenue / total_trips if total_trips else None
    average_duration = weighted_average(
        filtered_daily["avg_trip_duration"], filtered_daily["total_trips"]
    )
    average_distance = weighted_average(
        filtered_daily["avg_trip_distance"], filtered_daily["total_trips"]
    )

    kpis = st.columns(5)
    kpis[0].metric("Total trips", f"{total_trips:,}")
    kpis[1].metric("Total revenue", f"${total_revenue:,.2f}")
    kpis[2].metric(
        "Average revenue / trip",
        f"${average_revenue:,.2f}" if average_revenue is not None else "N/A",
    )
    kpis[3].metric("Weighted avg. duration", _format_weighted(average_duration, "min"))
    kpis[4].metric("Weighted avg. distance", _format_weighted(average_distance, "mi"))
    st.caption(
        f"Selected period: {start_date:%b %d, %Y} – {end_date:%b %d, %Y} · "
        f"{len(selected_zone_ids):,} pickup zones"
    )

    if section == "Overview":
        _render_overview(filtered_daily, start_date, end_date)
    elif section == "Demand":
        _render_demand(filtered_hourly, hours)
    elif section == "Geography":
        _render_geography(filtered_daily)
    elif section == "Data quality":
        _render_data_quality(daily, hourly, zones, hours)
    else:
        _render_assistant(
            filtered_daily,
            filtered_hourly,
            daily,
            hourly,
            zones,
            hours,
            scope,
        )

    with st.expander("View filtered daily-zone data"):
        display_columns = [
            "date",
            "borough",
            "zone_name",
            "total_trips",
            "total_revenue",
            "avg_trip_duration",
            "avg_trip_distance",
        ]
        st.dataframe(
            filtered_daily[display_columns].sort_values(
                ["date", "total_trips"], ascending=[False, False]
            ),
            width="stretch",
            hide_index=True,
        )
        st.download_button(
            "Download filtered daily-zone data",
            data=filtered_daily[display_columns].to_csv(index=False).encode("utf-8"),
            file_name="nyc_taxi_filtered_daily_zone_metrics.csv",
            mime="text/csv",
        )

    st.caption(
        "Source: local aggregated Gold exports. Trips and revenue are additive; "
        "duration and distance are trip-weighted estimates from rounded aggregates."
    )


if __name__ == "__main__":
    main()
