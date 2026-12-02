
import os
import psycopg2


def validate_warehouse():
    conn = psycopg2.connect(
        host=os.environ["PG_HOST"],
        port=os.environ["PG_PORT"],
        dbname=os.environ["PG_DATABASE"],
        user=os.environ["PG_USER"],
        password=os.environ["PG_PASSWORD"],
    )

    try:
        with conn.cursor() as cur:

            # Check fact table row counts and trip totals
            cur.execute("""
                SELECT
                    COUNT(*),
                    COALESCE(SUM(total_trips), 0)
                FROM facthourlydemand
            """)
            hourly_rows, hourly_trips = cur.fetchone()

            cur.execute("""
                SELECT
                    COUNT(*),
                    COALESCE(SUM(total_trips), 0)
                FROM factdailyzonemetrics
            """)
            daily_rows, daily_trips = cur.fetchone()

            # Check duplicate grains
            cur.execute("""
                SELECT COUNT(*)
                FROM (
                    SELECT date_key, hour_key, location_id
                    FROM facthourlydemand
                    GROUP BY date_key, hour_key, location_id
                    HAVING COUNT(*) > 1
                ) duplicates
            """)
            hourly_duplicates = cur.fetchone()[0]

            cur.execute("""
                SELECT COUNT(*)
                FROM (
                    SELECT date_key, location_id
                    FROM factdailyzonemetrics
                    GROUP BY date_key, location_id
                    HAVING COUNT(*) > 1
                ) duplicates
            """)
            daily_duplicates = cur.fetchone()[0]

            # Validate the results
            checks = {
                "hourly_fact_not_empty": hourly_rows > 0,
                "daily_fact_not_empty": daily_rows > 0,
                "trip_totals_match": hourly_trips == daily_trips,
                "no_hourly_duplicates": hourly_duplicates == 0,
                "no_daily_duplicates": daily_duplicates == 0,
            }

            print("WAREHOUSE VALIDATION RESULTS")

            for check, passed in checks.items():
                print(f"{check}: {'PASS' if passed else 'FAIL'}")

            print(f"Hourly rows: {hourly_rows}")
            print(f"Daily rows: {daily_rows}")
            print(f"Hourly trips: {hourly_trips}")
            print(f"Daily trips: {daily_trips}")

            if not all(checks.values()):
                raise ValueError(
                    "Warehouse validation failed."
                )

            print("All warehouse validation checks passed.")

    finally:
        conn.close()
