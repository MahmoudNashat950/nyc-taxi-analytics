import os
from pathlib import Path
import psycopg2
import pyarrow.dataset as ds
from psycopg2.extras import execute_values
from pipeline.logger import get_logger

logger = get_logger("warehouse")

BASE_DIR = Path(__file__).resolve().parent.parent

GOLD_DIR = BASE_DIR / "data" / "gold"

def get_postgres_connection():
    required_vars = [
        "PG_HOST",
        "PG_PORT",
        "PG_DATABASE",
        "PG_USER",
        "PG_PASSWORD"
    ]

    missing = [
        var for var in required_vars
        if not os.getenv(var)
    ]

    if missing:
        raise EnvironmentError(
            f"Missing PostgreSQL environment variables: {missing}"
        )

    logger.info("Connecting to PostgreSQL warehouse")

    conn = psycopg2.connect(
    host=os.getenv("PG_HOST"),
    port=os.getenv("PG_PORT"),
    database=os.getenv("PG_DATABASE"),
    user=os.getenv("PG_USER"),
    password=os.getenv("PG_PASSWORD")
    )

    logger.info("PostgreSQL warehouse connection established")

    return conn

def load_dim_date(conn, month: str):
    """
    Load event dates from Gold into dimdate.
    Supports late-arriving records and historical event dates.
    """
    from datetime import date

    logger.info("Starting dimdate load for month %s", month)
    event_dates = get_gold_event_dates(month)

    rows = []

    for event_date in event_dates:
        rows.append((
            make_date_key(event_date),
            event_date,
            event_date.year,
            event_date.month,
            event_date.day,
            event_date.strftime("%A"),
            event_date.weekday() >= 5
        ))

    with conn.cursor() as cur:
        execute_values(
            cur,
            """
            INSERT INTO dimdate (
                date_key, full_date, year, month,
                day, day_name, is_weekend
            )
            VALUES %s
            ON CONFLICT (date_key)
            DO UPDATE SET
                full_date = EXCLUDED.full_date,
                year = EXCLUDED.year,
                month = EXCLUDED.month,
                day = EXCLUDED.day,
                day_name = EXCLUDED.day_name,
                is_weekend = EXCLUDED.is_weekend
            """,
            rows
        )

        logger.info(
            "dimdate loaded/upserted: %s records for month %s",
            len(rows),
            month
        )

def load_dim_hour(conn):
    """
    Generate and load the 24 hours of the day into dimhour.
    """
    logger.info("Starting dimhour load")
    rows = []

    for hour in range(24):
        if 6 <= hour <= 11:
            period = "Morning"
        elif 12 <= hour <= 16:
            period = "Afternoon"
        elif 17 <= hour <= 20:
            period = "Evening"
        else:
            period = "Night"

        rows.append((
            hour,
            f"{hour:02d}:00",
            period
        ))

    with conn.cursor() as cur:
        execute_values(
            cur,
            """
            INSERT INTO dimhour (
                hour_key, hour_label, time_period
            )
            VALUES %s
            ON CONFLICT (hour_key)
            DO UPDATE SET
                hour_label = EXCLUDED.hour_label,
                time_period = EXCLUDED.time_period
            """,
            rows
        )

    logger.info("dimhour loaded/upserted: %s records", len(rows))


def load_dim_zone(conn):
    """
    Load taxi zone reference data from the Bronze CSV into dimzone.
    """
    import csv

    logger.info("Starting dimzone load")
    csv_path = BASE_DIR / "data" / "bronze" / "taxi_zone_lookup.csv"

    if not csv_path.exists():
        raise FileNotFoundError(
            f"Zone lookup CSV not found: {csv_path}"
        )

    rows = []

    with csv_path.open(
        mode="r",
        newline="",
        encoding="utf-8-sig"
    ) as file:
        reader = csv.DictReader(file)

        required_columns = {
            "LocationID", "Borough", "Zone", "service_zone"
        }

        if not required_columns.issubset(reader.fieldnames or []):
            raise ValueError("Zone CSV is missing required columns.")

        seen_ids = set()

        for record in reader:
            location_id = int(record["LocationID"])

            if location_id in seen_ids:
                raise ValueError(
                    f"Duplicate LocationID found: {location_id}"
                )

            if not record["LocationID"].strip():
                raise ValueError("Null LocationID found.")

            seen_ids.add(location_id)

            rows.append((
                location_id,
                record["Borough"] or None,
                record["Zone"] or None,
                record["service_zone"] or None
            ))

    if not rows:
        raise ValueError("Zone lookup CSV contains no records.")

    with conn.cursor() as cur:
        execute_values(
            cur,
            """
            INSERT INTO dimzone (
                location_id, borough, zone_name, service_zone
            )
            VALUES %s
            ON CONFLICT (location_id)
            DO UPDATE SET
                borough = EXCLUDED.borough,
                zone_name = EXCLUDED.zone_name,
                service_zone = EXCLUDED.service_zone
            """,
            rows
        )

    logger.info("dimzone loaded/upserted: %s records", len(rows))


def load_dimensions(month: str):
    """
    Load all dimensions in one PostgreSQL transaction.
    """
    logger.info("Starting dimension load for month %s", month)
    conn = get_postgres_connection()

    try:
        load_dim_date(conn, month)
        load_dim_hour(conn)
        load_dim_zone(conn)

        conn.commit()
        logger.info("All dimensions committed successfully for month %s", month)

    except Exception:
        logger.exception("Dimension transaction failed; rolling back")
        conn.rollback()
        raise

    finally:
        conn.close()

def read_gold_dataset(dataset_name: str):
    """
    Read a partitioned Gold dataset from Parquet.
    """
    logger.info("Reading Gold dataset %s", dataset_name)
    dataset_path = GOLD_DIR / dataset_name

    if not dataset_path.exists():
        raise FileNotFoundError(
            f"Gold dataset not found: {dataset_path}"
        )

    dataset = ds.dataset(
        str(dataset_path),
        format="parquet",
        partitioning="hive"
    )
    logger.info("Gold dataset %s is ready", dataset_name)
    return dataset


def read_gold_for_date(dataset_name: str, target_date ,   month: str=None):
    """
    Read Gold records for one event date.
    """
    dataset = read_gold_dataset(dataset_name)
    logger.info("Reading Gold dataset %s for %s", dataset_name, target_date)

    date_filter = ds.field("pickup_date") == target_date

    if month is not None:
        date_filter = date_filter & (ds.field("month") == month)

    table = dataset.to_table(filter=date_filter)

    rows = table.to_pylist()
    logger.info(
        "Read %s rows from Gold dataset %s for %s",
        len(rows),
        dataset_name,
        target_date
    )
    return rows

def make_date_key(value):
    """
    Convert a Python date into YYYYMMDD integer format.
    """
    return int(value.strftime("%Y%m%d"))

def validate_gold_rows(rows: list, required_columns: set):
    """
    Validate required fields before warehouse loading.
    """
    for index, row in enumerate(rows):
        missing = required_columns - row.keys()

        if missing:
            raise ValueError(
                f"Row {index} is missing columns: {sorted(missing)}"
            )

        if any(row[column] is None for column in required_columns):
            raise ValueError(
                f"Row {index} contains NULL values in required columns."
            )

    return True



def build_hourly_fact_rows(rows: list):
    """
    Aggregate Gold demand across source months
    and map it to PostgreSQL hourly fact records.
    """
    logger.info("Preparing hourly fact rows from %s Gold rows", len(rows))

    required = {
        "pickup_date",
        "pickup_hour",
        "pu_location_id",
        "total_trips"
    }

    validate_gold_rows(rows, required)

    aggregated = {}

    for row in rows:
        key = (
            make_date_key(row["pickup_date"]),
            row["pickup_hour"],
            row["pu_location_id"]
        )

        aggregated[key] = (
            aggregated.get(key, 0) + row["total_trips"]
        )

    fact_rows = [
        (date_key, hour_key, location_id, total_trips)
        for (date_key, hour_key, location_id), total_trips
        in aggregated.items()
    ]

    grains = [(row[0], row[1], row[2]) for row in fact_rows]

    if len(grains) != len(set(grains)):
        raise ValueError("Duplicate hourly fact grain detected.")

    logger.info(
        "Prepared %s hourly fact rows from %s Gold rows",
        len(fact_rows),
        len(rows)
    )

    return fact_rows



def build_daily_fact_rows(revenue_rows: list, performance_rows: list):
    """
    Combine and aggregate Gold revenue and performance
    into daily fact records across source months.
    """
    logger.info(
        "Preparing daily fact rows from %s revenue and %s performance rows",
        len(revenue_rows),
        len(performance_rows)
    )

    revenue_required = {
        "pickup_date",
        "pu_location_id",
        "total_revenue",
        "avg_trip_revenue",
        "total_trips"
    }

    performance_required = {
        "pickup_date",
        "pu_location_id",
        "avg_trip_duration_minutes",
        "avg_trip_distance",
        "total_trips"
    }

    validate_gold_rows(revenue_rows, revenue_required)
    validate_gold_rows(performance_rows, performance_required)

    # Aggregate revenue by daily business grain.
    revenue_map = {}

    for row in revenue_rows:
        key = (row["pickup_date"], row["pu_location_id"])

        if key not in revenue_map:
            revenue_map[key] = {
                "pickup_date": row["pickup_date"],
                "pu_location_id": row["pu_location_id"],
                "total_revenue": 0,
                "total_trips": 0
            }

        revenue_map[key]["total_revenue"] += row["total_revenue"]
        revenue_map[key]["total_trips"] += row["total_trips"]

    for revenue in revenue_map.values():
        revenue["avg_trip_revenue"] = (
            revenue["total_revenue"] / revenue["total_trips"]
        )

    # Aggregate performance using trip-weighted averages.
    performance_map = {}

    for row in performance_rows:
        key = (row["pickup_date"], row["pu_location_id"])

        if key not in performance_map:
            performance_map[key] = {
                "total_trips": 0,
                "weighted_duration": 0,
                "weighted_distance": 0
            }

        trips = row["total_trips"]

        performance_map[key]["total_trips"] += trips
        performance_map[key]["weighted_duration"] += (
            row["avg_trip_duration_minutes"] * trips
        )
        performance_map[key]["weighted_distance"] += (
            row["avg_trip_distance"] * trips
        )

    for performance in performance_map.values():
        trips = performance["total_trips"]

        if trips <= 0:
            raise ValueError("Invalid trip count in performance aggregation.")

        performance["avg_trip_duration_minutes"] = (
            performance["weighted_duration"] / trips
        )
        performance["avg_trip_distance"] = (
            performance["weighted_distance"] / trips
        )

    # Validate matching daily grains.
    if revenue_map.keys() != performance_map.keys():
        raise ValueError("Revenue and performance grains do not match.")

    fact_rows = []

    for key, revenue in revenue_map.items():
        performance = performance_map[key]

        if revenue["total_trips"] != performance["total_trips"]:
            raise ValueError(f"Trip count mismatch for grain: {key}")

        fact_rows.append((
            make_date_key(revenue["pickup_date"]),
            revenue["pu_location_id"],
            revenue["total_trips"],
            revenue["total_revenue"],
            revenue["avg_trip_revenue"],
            performance["avg_trip_duration_minutes"],
            performance["avg_trip_distance"]
        ))

    logger.info("Prepared %s daily fact rows", len(fact_rows))
    return fact_rows


def load_hourly_fact_rows(conn, fact_rows: list, date_key: int):
    """
    Replace hourly fact records for one date transactionally.
    """
    if any(row[0] != date_key for row in fact_rows):
        raise ValueError("Fact rows contain a different date_key.")

    with conn.cursor() as cursor:
        # Remove existing records for this date
        cursor.execute(
            """
            DELETE FROM facthourlydemand
            WHERE date_key = %s
            """,
            (date_key,)
        )

        # Insert the replacement records in bulk
        if fact_rows:
            execute_values(
                cursor,
                """
                INSERT INTO facthourlydemand
                (date_key, hour_key, location_id, total_trips)
                VALUES %s
                """,
                fact_rows
            )

        logger.info("Hourly rows replaced for %s: %s", date_key, len(fact_rows))


def load_daily_fact_rows(conn, fact_rows: list, date_key: int):
    """
    Replace daily fact records for one event date.
    Delete existing records even when no replacement rows exist.
    """

    if any(row[0] != date_key for row in fact_rows):
        raise ValueError("Fact rows contain a different date_key.")

    with conn.cursor() as cursor:

        cursor.execute(
            """
            DELETE FROM factdailyzonemetrics
            WHERE date_key = %s
            """,
            (date_key,)
        )

        if fact_rows:
            execute_values(
                cursor,
                """
                INSERT INTO factdailyzonemetrics (
                    date_key,
                    location_id,
                    total_trips,
                    total_revenue,
                    avg_trip_revenue,
                    avg_trip_duration,
                    avg_trip_distance
                )
                VALUES %s
                """,
                fact_rows
            )

        logger.info(
            "Daily rows replaced for date_key %s: %s",
            date_key,
            len(fact_rows)
        )



def load_fact_tables(
    hourly_rows: list,
    daily_rows: list,
    date_key: int
):
    """
    Load both fact tables in one atomic transaction.
    """
    logger.info("Starting warehouse fact load for date_key %s", date_key)
    conn = get_postgres_connection()

    try:
        load_hourly_fact_rows(conn, hourly_rows, date_key)
        load_daily_fact_rows(conn, daily_rows, date_key)

        conn.commit()
        logger.info("Warehouse transaction committed successfully")

    except Exception:
        logger.exception("Warehouse fact transaction failed; rolling back")
        conn.rollback()
        raise

    finally:
        conn.close()

def get_gold_event_dates(month: str):
    """
    Return all distinct event dates in a Gold source-month partition.
    """
    dataset = read_gold_dataset("gold_demand")

    table = dataset.to_table(
        columns=["pickup_date"],
        filter=ds.field("month") == month
    )

    dates = sorted(set(table.column("pickup_date").to_pylist()))

    if not dates:
        raise ValueError(f"No Gold demand records found for {month}")

    logger.info("Found %s Gold event dates for month %s", len(dates), month)
    return dates

def get_existing_gold_event_dates(month: str):
    """
    Return existing event dates for a source month.
    Return an empty list if the partition does not exist.
    """
    partition_path = GOLD_DIR / "gold_demand" / f"month={month}"

    if not partition_path.exists():
        logger.info(
            "No existing Gold partition found for %s",
            month
        )
        return []

    dataset = ds.dataset(
        str(partition_path),
        format="parquet"
    )

    table = dataset.to_table(columns=["pickup_date"])

    dates = sorted(set(table.column("pickup_date").to_pylist()))

    logger.info(
        "Found %s existing event dates for %s",
        len(dates),
        month
    )

    return dates

def build_monthly_fact_batches(month: str):
    """
    Prepare hourly and daily fact rows for every event date
    in a Gold source-month partition.
    No database writes are performed.
    """
    batches = []

    logger.info("Starting monthly fact preparation for %s", month)
    event_dates = get_gold_event_dates(month)

    logger.info(
        "Preparing monthly fact batches for %s event dates",
        len(event_dates)
    )

    for target_date in event_dates:
        demand = read_gold_for_date("gold_demand", target_date , month)
        revenue = read_gold_for_date("gold_revenue", target_date, month)
        performance = read_gold_for_date(
            "gold_trip_performance",
            target_date,
            month
        )

        hourly_rows = build_hourly_fact_rows(demand)
        daily_rows = build_daily_fact_rows(revenue, performance)

        hourly_trips = sum(row[3] for row in hourly_rows)
        daily_trips = sum(row[2] for row in daily_rows)

        if hourly_trips != daily_trips:
            raise ValueError(
                f"Trip count mismatch for {target_date}: "
                f"hourly={hourly_trips}, daily={daily_trips}"
            )

        batches.append((
            make_date_key(target_date),
            hourly_rows,
            daily_rows
        ))

    logger.info(
        "Prepared %s monthly batches (%s hourly, %s daily fact rows)",
        len(batches),
        sum(len(batch[1]) for batch in batches),
        sum(len(batch[2]) for batch in batches)
    )
    return batches


def build_fact_batches_for_dates(event_dates: list):
    """
    Prepare fact rows for affected event dates.
    Read all Gold source-month partitions for each event date
    to include late-arriving records.
    No database writes are performed.
    """
    batches = []

    event_dates = sorted(set(event_dates))

    logger.info(
        "Starting fact preparation for %s affected event dates",
        len(event_dates)
    )

    for target_date in event_dates:
        demand = read_gold_for_date("gold_demand", target_date)
        revenue = read_gold_for_date("gold_revenue", target_date)
        performance = read_gold_for_date(
            "gold_trip_performance",
            target_date
        )

        hourly_rows = build_hourly_fact_rows(demand)
        daily_rows = build_daily_fact_rows(revenue, performance)

        hourly_trips = sum(row[3] for row in hourly_rows)
        daily_trips = sum(row[2] for row in daily_rows)

        if hourly_trips != daily_trips:
            raise ValueError(
                f"Trip count mismatch for {target_date}: "
                f"hourly={hourly_trips}, daily={daily_trips}"
            )

        batches.append((
            make_date_key(target_date),
            hourly_rows,
            daily_rows
        ))

    logger.info(
        "Prepared %s affected-date batches (%s hourly, %s daily fact rows)",
        len(batches),
        sum(len(batch[1]) for batch in batches),
        sum(len(batch[2]) for batch in batches)
    )

    return batches



def load_monthly_fact_batches(batches: list):
    """
    Load all event-date batches in one atomic transaction.
    """
    date_keys = [batch[0] for batch in batches]

    if len(date_keys) != len(set(date_keys)):
            raise ValueError("Duplicate date batches detected.")
    logger.info("Starting monthly warehouse load for %s batches", len(batches))
    conn = get_postgres_connection()

    try:
        for date_key, hourly_rows, daily_rows in batches:
            load_hourly_fact_rows(conn, hourly_rows, date_key)
            load_daily_fact_rows(conn, daily_rows, date_key)

        conn.commit()
        logger.info(
            "Monthly warehouse load committed: %s event dates, "
            "%s hourly and %s daily fact rows",
            len(batches),
            sum(len(batch[1]) for batch in batches),
            sum(len(batch[2]) for batch in batches)
        )

    except Exception:
        logger.exception("Monthly warehouse transaction failed; rolling back")
        conn.rollback()
        raise

    finally:
        conn.close()