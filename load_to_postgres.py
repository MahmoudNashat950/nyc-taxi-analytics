
import os
import psycopg2
import pyarrow.parquet as pq

BASE = "data/sql_staging"

conn = psycopg2.connect(
    host="localhost",
    port=5433,
    database="nyc_taxi",
    user="mahmoud",
    password=os.environ["PG_PASSWORD"]
)

tables = {
    "dim_date": "dimdate",
    "dim_hour": "dimhour",
    "dim_zone": "dimzone",
    "fact_hourly_demand": "facthourlydemand",
    "fact_daily_zone_metrics": "factdailyzonemetrics"
}

try:
    with conn.cursor() as cur:
        for folder, table in tables.items():
            path = os.path.join(BASE, folder)
            parquet_files = [
                os.path.join(path, f)
                for f in os.listdir(path)
                if f.endswith(".parquet")
            ]

            for file in parquet_files:
                parquet = pq.read_table(file)
                columns = parquet.column_names

                for row in parquet.to_pylist():
                    values = [row[col] for col in columns]
                    placeholders = ", ".join(["%s"] * len(columns))
                    column_names = ", ".join(columns)

                    cur.execute(
                        f"INSERT INTO {table} ({column_names}) "
                        f"VALUES ({placeholders})",
                        values
                    )

            print(f"Loaded {table}")

    conn.commit()
    print("All tables loaded successfully.")

except Exception:
    conn.rollback()
    raise

finally:
    conn.close()
