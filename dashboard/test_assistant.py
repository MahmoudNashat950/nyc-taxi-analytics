import os
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))

import app as dashboard_app
from dashboard.assistant import (
    ANALYTICS_TOOLS,
    AssistantError,
    _PLANNER_INSTRUCTIONS,
    _monthly_revenue_trend,
    ask_warehouse_assistant,
    execute_analytics_tool,
)


class _FakeCompletions:
    def __init__(self, tool_name: str) -> None:
        self.tool_name = tool_name
        self.calls = 0
        self.last_request: dict[str, object] = {}

    def create(self, **kwargs: object) -> SimpleNamespace:
        self.calls += 1
        if "tools" in kwargs:
            self.last_request = kwargs
            tool_call = SimpleNamespace(
                function=SimpleNamespace(name=self.tool_name, arguments="{}")
            )
            message = SimpleNamespace(tool_calls=[tool_call])
        else:
            message = SimpleNamespace(content="Answer based on verified evidence.")
        return SimpleNamespace(choices=[SimpleNamespace(message=message)])


class _FakeClient:
    def __init__(self, tool_name: str) -> None:
        self.chat = SimpleNamespace(
            completions=_FakeCompletions(tool_name)
        )


class AssistantToolTests(unittest.TestCase):
    def setUp(self) -> None:
        self.daily = pd.DataFrame(
            [
                {
                    "date": pd.Timestamp("2026-01-01"),
                    "date_key": 20260101,
                    "location_id": 1,
                    "borough": "Manhattan",
                    "zone_name": "Zone One",
                    "total_trips": 10,
                    "total_revenue": 100.0,
                    "avg_trip_revenue": 10.0,
                    "avg_trip_duration": 2.5,
                    "avg_trip_distance": 1.0,
                },
                {
                    "date": pd.Timestamp("2026-01-01"),
                    "date_key": 20260101,
                    "location_id": 2,
                    "borough": "Queens",
                    "zone_name": "Zone Two",
                    "total_trips": 30,
                    "total_revenue": 450.0,
                    "avg_trip_revenue": 15.0,
                    "avg_trip_duration": 5.0,
                    "avg_trip_distance": 3.0,
                },
            ]
        )
        self.hourly = pd.DataFrame(
            [
                {
                    "date_key": 20260101,
                    "hour_key": 0,
                    "location_id": 1,
                    "total_trips": 10,
                },
                {
                    "date_key": 20260101,
                    "hour_key": 18,
                    "location_id": 2,
                    "total_trips": 30,
                },
            ]
        )
        self.zones = pd.DataFrame(
            [
                {
                    "location_id": 1,
                    "borough": "Manhattan",
                    "zone_name": "Zone One",
                    "service_zone": "Yellow Zone",
                },
                {
                    "location_id": 2,
                    "borough": "Queens",
                    "zone_name": "Zone Two",
                    "service_zone": "Yellow Zone",
                },
            ]
        )
        self.hours = pd.DataFrame(
            [
                {"hour_key": 0, "hour_label": "00:00", "time_period": "Night"},
                {"hour_key": 18, "hour_label": "18:00", "time_period": "Evening"},
            ]
        )

    def test_kpis_weight_averages_by_trip_count(self) -> None:
        result = execute_analytics_tool(
            "kpi_summary", {}, self.daily, self.hourly, self.zones, self.hours
        )
        self.assertEqual(result["total_trips"], 40)
        self.assertEqual(result["total_revenue"], 550.0)
        self.assertEqual(result["average_revenue_per_trip"], 13.75)
        self.assertEqual(result["weighted_average_duration_minutes"], 4.375)
        self.assertEqual(result["weighted_average_distance_miles"], 2.5)

    def test_hourly_profile_uses_fact_counts_and_dimension_labels(self) -> None:
        result = execute_analytics_tool(
            "hourly_demand_profile", {}, self.daily, self.hourly, self.zones, self.hours
        )
        self.assertEqual(
            result["busiest_hours"],
            [{"hour_label": "18:00", "total_trips": 30}],
        )

    def test_monthly_revenue_sums_orders_and_finds_peak(self) -> None:
        daily = pd.DataFrame(
            {
                "date": pd.to_datetime(
                    ["2026-03-01", "2026-01-31", "2026-02-01", "2026-01-05"]
                ),
                "total_revenue": [50.0, 200.115, 500.8, 100.111],
            }
        )

        result = _monthly_revenue_trend(daily)

        self.assertEqual(
            result["monthly_revenue"],
            [
                {"month": "January 2026", "total_revenue": 300.23},
                {"month": "February 2026", "total_revenue": 500.8},
                {"month": "March 2026", "total_revenue": 50.0},
            ],
        )
        self.assertEqual(
            result["highest_revenue_month"],
            {"month": "February 2026", "total_revenue": 500.8},
        )
        self.assertIn("grouped by calendar month", result["calculation"])

    def test_monthly_revenue_trend_returns_no_data_for_empty_input(self) -> None:
        result = _monthly_revenue_trend(
            pd.DataFrame(
                {
                    "date": pd.Series(dtype="datetime64[ns]"),
                    "total_revenue": pd.Series(dtype="float64"),
                }
            )
        )

        self.assertEqual(result["status"], "no_data")
        self.assertEqual(result["operation"], "monthly revenue trend")

    def test_monthly_revenue_tool_is_registered_and_executes(self) -> None:
        tool_names = {tool["function"]["name"] for tool in ANALYTICS_TOOLS}
        self.assertIn("monthly_revenue_trend", tool_names)
        tool = next(
            tool
            for tool in ANALYTICS_TOOLS
            if tool["function"]["name"] == "monthly_revenue_trend"
        )
        self.assertIn("active dashboard filters", tool["function"]["description"])

        result = execute_analytics_tool(
            "monthly_revenue_trend",
            {},
            self.daily,
            self.hourly,
            self.zones,
            self.hours,
        )

        self.assertEqual(
            result["monthly_revenue"],
            [{"month": "January 2026", "total_revenue": 550.0}],
        )

    def test_planner_routes_monthly_revenue_questions_to_monthly_tool(self) -> None:
        self.assertIn("monthly revenue", _PLANNER_INSTRUCTIONS)
        self.assertIn("revenue by month", _PLANNER_INSTRUCTIONS)
        self.assertIn("monthly_revenue_trend", _PLANNER_INSTRUCTIONS)
        self.assertIn("Prefer this tool over", _PLANNER_INSTRUCTIONS)

    def test_empty_data_and_unrecognized_arguments_are_safe(self) -> None:
        empty_result = execute_analytics_tool(
            "rank_boroughs_by_trips",
            {},
            self.daily.iloc[:0],
            self.hourly.iloc[:0],
            self.zones,
            self.hours,
        )
        self.assertEqual(empty_result["status"], "no_data")
        with self.assertRaises(AssistantError):
            execute_analytics_tool(
                "warehouse_schema",
                {"sql": "DROP TABLE"},
                self.daily,
                self.hourly,
                self.zones,
                self.hours,
            )

    def test_quality_report_separates_full_export_from_reporting_window(self) -> None:
        outside_daily = self.daily.iloc[[0]].copy()
        outside_daily["date"] = pd.Timestamp("2026-10-01")
        outside_daily["date_key"] = 20261001
        outside_daily["total_trips"] = 5
        outside_hourly = self.hourly.iloc[[0]].copy()
        outside_hourly["date_key"] = 20261001
        outside_hourly["total_trips"] = 5
        full_daily = pd.concat([self.daily, outside_daily], ignore_index=True)
        full_hourly = pd.concat([self.hourly, outside_hourly], ignore_index=True)

        result = execute_analytics_tool(
            "data_quality_summary",
            {},
            self.daily,
            self.hourly,
            self.zones,
            self.hours,
            full_daily=full_daily,
            full_hourly=full_hourly,
        )
        self.assertEqual(result["full_export_daily_trips"], 45)
        self.assertEqual(result["full_export_hourly_trips"], 45)
        self.assertEqual(result["reporting_window_daily_trips"], 40)
        self.assertEqual(result["outside_reporting_window_trips"], 5)
        self.assertTrue(result["full_export_daily_hourly_reconcile_by_date_zone"])

    def test_required_questions_use_allowlisted_local_tools(self) -> None:
        cases = [
            ("Which borough has the highest trip volume?", "rank_boroughs_by_trips"),
            ("What is the busiest hour?", "hourly_demand_profile"),
            ("Which zone generates the highest revenue?", "rank_zones_by_revenue"),
            (
                "Explain FactDailyZoneMetrics and FactHourlyDemand.",
                "warehouse_schema",
            ),
        ]
        for question, tool_name in cases:
            with self.subTest(question=question):
                client = _FakeClient(tool_name)
                answer, evidence = ask_warehouse_assistant(
                    client,
                    "test-model",
                    question,
                    self.daily,
                    self.hourly,
                    self.zones,
                    self.hours,
                    "all dates, boroughs, and zones",
                )
                self.assertIn("verified evidence", answer)
                self.assertEqual(evidence["status"], "ok")
                self.assertEqual(client.chat.completions.calls, 2)

    def test_groq_configuration_prefers_environment_then_streamlit_secrets(self) -> None:
        with patch.dict(os.environ, {"GROQ_API_KEY": "environment-key"}):
            self.assertEqual(dashboard_app._get_groq_api_key(), "environment-key")

        with patch.dict(os.environ, {"GROQ_API_KEY": ""}):
            with patch.object(
                dashboard_app.st, "secrets", {"GROQ_API_KEY": "streamlit-key"}
            ):
                self.assertEqual(dashboard_app._get_groq_api_key(), "streamlit-key")

        with patch.dict(os.environ, {"GROQ_API_KEY": ""}):
            with patch.object(dashboard_app.st, "secrets", {}):
                self.assertIsNone(dashboard_app._get_groq_api_key())

    def test_groq_client_uses_openai_sdk_with_groq_endpoint(self) -> None:
        with patch("app.OpenAI") as openai_sdk:
            dashboard_app._create_groq_client("test-key")
        openai_sdk.assert_called_once_with(
            api_key="test-key",
            base_url="https://api.groq.com/openai/v1",
            timeout=30.0,
        )

    def test_groq_model_uses_configured_value_or_default(self) -> None:
        with patch.dict(os.environ, {"GROQ_MODEL": "custom/model"}):
            self.assertEqual(dashboard_app._get_groq_model(), "custom/model")
        with patch.dict(os.environ, {"GROQ_MODEL": ""}):
            self.assertEqual(
                dashboard_app._get_groq_model(), "openai/gpt-oss-120b"
            )
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(
                dashboard_app._get_groq_model(), "openai/gpt-oss-120b"
            )

    def test_tool_request_uses_single_non_strict_groq_compatible_call(self) -> None:
        client = _FakeClient("rank_boroughs_by_trips")
        ask_warehouse_assistant(
            client,
            "openai/gpt-oss-120b",
            "Which borough has the most trips?",
            self.daily,
            self.hourly,
            self.zones,
            self.hours,
            "all dates, boroughs, and zones",
        )
        request = client.chat.completions.last_request
        self.assertEqual(request["tool_choice"], "required")
        self.assertIs(request["parallel_tool_calls"], False)
        self.assertTrue(
            all("strict" not in tool["function"] for tool in request["tools"])
        )


if __name__ == "__main__":
    unittest.main()
