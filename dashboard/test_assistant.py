import unittest
from types import SimpleNamespace

import pandas as pd

from dashboard.assistant import (
    AssistantError,
    ask_warehouse_assistant,
    execute_analytics_tool,
)


class _FakeCompletions:
    def __init__(self, tool_name: str) -> None:
        self.tool_name = tool_name
        self.calls = 0

    def create(self, **kwargs: object) -> SimpleNamespace:
        self.calls += 1
        if "tools" in kwargs:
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


if __name__ == "__main__":
    unittest.main()
