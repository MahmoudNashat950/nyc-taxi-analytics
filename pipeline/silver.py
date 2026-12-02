from pathlib import Path
from pyspark.sql import SparkSession
from pyspark.sql import functions as F
from pipeline.logger import get_logger


logger = get_logger("silver")

BASE_DIR = Path(__file__).resolve().parent.parent
BRONZE_DIR = BASE_DIR / "data" / "bronze"
SILVER_DIR = BASE_DIR / "data" / "silver" / "yellow_taxi"
QUARANTINE_DIR = BASE_DIR / "data" / "quarantine" / "invalid_timestamps"


def transform_silver(month: str):
    """
    Transform one month's Bronze taxi data into Silver and Quarantine.
    Expected month format: YYYY-MM
    """
    logger.info(f"Starting Silver transformation for {month}")

    source_path = BRONZE_DIR / f"yellow_tripdata_{month}.parquet"
    silver_path = SILVER_DIR / f"month={month}"
    quarantine_path = QUARANTINE_DIR / f"month={month}"

    if not source_path.exists():
        raise FileNotFoundError(f"Bronze source not found: {source_path}")

    spark = (
        SparkSession.builder
        .master("local[2]")
        .appName(f"NYC_Taxi_Silver_{month}")
        .getOrCreate()
    )

    try:
        # 1. Read Bronze
        df_bronze = spark.read.parquet(str(source_path))
        bronze_rows = df_bronze.count()

        logger.info(f"Bronze input rows: {bronze_rows:,}")

        # 2. Standardize column names
        column_mapping = {
            "VendorID": "vendor_id",
            "RatecodeID": "ratecode_id",
            "PULocationID": "pu_location_id",
            "DOLocationID": "do_location_id",
            "Airport_fee": "airport_fee",
        }

        df_silver = df_bronze

        for old_name, new_name in column_mapping.items():
            df_silver = df_silver.withColumnRenamed(
                old_name, new_name
            )

        # 3. Quarantine invalid timestamps
        df_quarantine = df_silver.filter(
            F.col("tpep_dropoff_datetime")
            < F.col("tpep_pickup_datetime")
        )

        quarantine_rows = df_quarantine.count()


        logger.info(f"Quarantined rows: {quarantine_rows:,}")

        df_silver = (
            df_silver
            .filter(
                F.col("tpep_dropoff_datetime")
                >= F.col("tpep_pickup_datetime")
            )
            .withColumn(
                "is_zero_duration",
                F.col("tpep_dropoff_datetime")
                == F.col("tpep_pickup_datetime")
            )
        )

        # 4. Calculate trip duration
        df_silver = df_silver.withColumn(
            "trip_duration_minutes",
            F.expr(
                "timestampdiff(SECOND, "
                "tpep_pickup_datetime, "
                "tpep_dropoff_datetime)"
            ) / 60.0
        )

        # 5. Derive date and hour
        df_silver = (
            df_silver
            .withColumn(
                "pickup_date",
                F.to_date("tpep_pickup_datetime")
            )
            .withColumn(
                "pickup_hour",
                F.hour("tpep_pickup_datetime")
            )
        )

        # Flag trips before the analytical cutoff date
        df_silver = df_silver.withColumn(
            "is_historical_date",
            F.col("pickup_date") < F.lit("2020-01-01").cast("date")
        )

        # 6. Distance quality flags
        df_silver = (
            df_silver
            .withColumn(
                "is_zero_distance",
                F.col("trip_distance") == 0
            )
            .withColumn(
                "is_suspicious_distance",
                F.col("trip_distance") > 100
            )
            .withColumn(
                "is_extreme_distance",
                F.col("trip_distance") > 1000
            )
        )

        # 7. Financial quality flags
        for col_name in ["fare_amount", "total_amount"]:
            flag_name = col_name.replace("_amount", "")

            df_silver = (
                df_silver
                .withColumn(
                    f"is_negative_{flag_name}",
                    F.col(col_name) < 0
                )
                .withColumn(
                    f"is_zero_{flag_name}",
                    F.col(col_name) == 0
                )
            )


       # 8. Remove exact duplicates
        source_columns = [
            column_mapping.get(column, column)
            for column in df_bronze.columns
        ]

        df_silver = df_silver.dropDuplicates(source_columns)

        # 9. Persist Silver and Quarantine separately
        df_silver.write.mode("overwrite").parquet(
            str(silver_path)
        )

        df_quarantine.write.mode("overwrite").parquet(
            str(quarantine_path)
        )

        # 10. Verify persisted output
        df_silver_check = spark.read.parquet(str(silver_path))
        silver_rows = df_silver_check.count()

        # 11. Data quality summary
        quality_summary = df_silver_check.agg(
            F.sum(F.col("is_zero_duration").cast("int")).alias("zero_duration"),
            F.sum(F.col("is_zero_distance").cast("int")).alias("zero_distance"),
            F.sum(F.col("is_suspicious_distance").cast("int")).alias("suspicious_distance"),
            F.sum(F.col("is_extreme_distance").cast("int")).alias("extreme_distance"),
            F.sum(F.col("is_negative_fare").cast("int")).alias("negative_fare"),
            F.sum(F.col("is_negative_total").cast("int")).alias("negative_total")
        ).first()

        logger.info("Silver Quality Summary:")
        logger.info("%s", quality_summary.asDict())

        logger.info(f"Month: {month}")
        logger.info(f"Bronze rows: {bronze_rows:,}")
        logger.info(f"Quarantine rows: {quarantine_rows:,}")
        logger.info(f"Silver rows: {silver_rows:,}")
        logger.info(f"Columns: {len(df_silver_check.columns)}")

        logger.info(f"Silver transformation completed successfully for {month}")

        return {
            "month": month,
            "bronze_rows": bronze_rows,
            "quarantine_rows": quarantine_rows,
            "silver_rows": silver_rows,
        }

    except Exception:
        logger.exception(
            f"Silver transformation failed for {month}"
        )
        raise

    finally:
        spark.stop()