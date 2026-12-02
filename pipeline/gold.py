from pathlib import Path

from pyspark.sql import SparkSession
from pyspark.sql import functions as F
from pipeline.logger import get_logger

logger = get_logger("gold")

BASE_DIR = Path(__file__).resolve().parent.parent

SILVER_DIR = BASE_DIR / "data" / "silver" / "yellow_taxi"
GOLD_DIR = BASE_DIR / "data" / "gold"

def build_gold(month: str):
    """
    Build monthly Gold aggregations from the corresponding Silver dataset.
    Expected month format: YYYY-MM
    """
    logger.info(f"Starting Gold transformation for {month}")
    silver_path = SILVER_DIR / f"month={month}"

    if not silver_path.exists():
        raise FileNotFoundError(
            f"Silver source not found: {silver_path}"
        )

    spark = (
        SparkSession.builder
        .master("local[2]")
        .appName(f"NYC_Taxi_Gold_{month}")
        .getOrCreate()
    )

    try:
        # 1. Read monthly Silver data
        df_silver = spark.read.parquet(str(silver_path))

        silver_rows = df_silver.count()

        # 2. Apply analytical date quality rule
        df_silver = df_silver.filter(
            F.col("pickup_date") >= F.lit("2020-01-01").cast("date")
        )

        eligible_rows = df_silver.count()

        logger.info(f"Silver input rows: {silver_rows:,}")
        logger.info(f"Eligible analytical rows: {eligible_rows:,}")
        logger.info(
            f"Excluded historical rows: {silver_rows - eligible_rows:,}"
        )
        # 2. Build Gold Demand
        df_gold_demand = (
            df_silver
            .groupBy(
                "pickup_date",
                "pickup_hour",
                "pu_location_id"
            )
            .agg(
                F.count("*").alias("total_trips")
            )
        )

        print("\nGold Demand Preview:")
        df_gold_demand.show(10, truncate=False)

        # 3. Validate Gold Demand
        demand_quality = df_gold_demand.agg(
            F.count("*").alias("total_rows"),

            F.sum(
                F.when(F.col("total_trips") <= 0, 1).otherwise(0)
            ).alias("invalid_trip_counts"),

            F.sum(
                F.when(
                    F.col("pickup_date").isNull() |
                    F.col("pickup_hour").isNull() |
                    F.col("pu_location_id").isNull(),
                    1
                            ).otherwise(0)
                        ).alias("null_dimension_rows")
                    ).first()

        logger.info("Gold Demand Quality:")
        logger.info("%s", demand_quality.asDict())

        if (
            demand_quality["invalid_trip_counts"] > 0
            or demand_quality["null_dimension_rows"] > 0
        ):
            raise ValueError("Gold Demand quality validation failed")


        # 4. Persist Gold Demand
        demand_path = GOLD_DIR / "gold_demand" / f"month={month}"

        df_gold_demand.write.mode("overwrite").parquet(
            str(demand_path)
        )

        # 5. Verify persisted output
        df_demand_check = spark.read.parquet(str(demand_path))
        written_rows = df_demand_check.count()

        if written_rows != demand_quality["total_rows"]:
            raise ValueError("Gold Demand row count mismatch")

        logger.info("Gold Demand saved successfully!")
        logger.info("Expected rows: %s", f"{demand_quality['total_rows']:,}")
        logger.info("Written rows: %s", f"{written_rows:,}")
        logger.info("Columns: %s", len(df_demand_check.columns))

        # 6. Build Gold Revenue
        df_gold_revenue = (
            df_silver
            .groupBy(
                "pickup_date",
                "pu_location_id"
            )
            .agg(
                F.sum("total_amount").alias("total_revenue"),
                F.avg("total_amount").alias("avg_trip_revenue"),
                F.count("*").alias("total_trips")
            )
        )

        # Round monetary metrics to 2 decimal places
        df_gold_revenue = (
            df_gold_revenue
            .withColumn(
                "total_revenue",
                F.round("total_revenue", 2)
            )
            .withColumn(
                "avg_trip_revenue",
                F.round("avg_trip_revenue", 2)
            )
        )

        print("\nGold Revenue Preview:")
        df_gold_revenue.show(10, truncate=False)

        # 7. Validate Gold Revenue
        revenue_quality = df_gold_revenue.agg(
            F.count("*").alias("total_rows"),

            F.sum(
                F.when(
                    F.col("pickup_date").isNull() |
                    F.col("pu_location_id").isNull(),
                    1
                ).otherwise(0)
            ).alias("null_dimension_rows"),

            F.sum(
                F.when(
                    F.col("total_revenue").isNull() |
                    F.col("avg_trip_revenue").isNull() |
                    F.col("total_trips").isNull(),
                    1
                ).otherwise(0)
            ).alias("null_metric_rows"),

            F.sum(
                F.when(F.col("total_trips") <= 0, 1).otherwise(0)
            ).alias("invalid_trip_counts"),

            F.sum(
                F.when(F.col("total_revenue") < 0, 1).otherwise(0)
            ).alias("negative_revenue_rows")
        ).first()

        logger.info("Gold Revenue Quality:")
        logger.info("%s", revenue_quality.asDict())

        if (
            revenue_quality["null_dimension_rows"] > 0
            or revenue_quality["null_metric_rows"] > 0
            or revenue_quality["invalid_trip_counts"] > 0
            or revenue_quality["negative_revenue_rows"] > 0
        ):
            raise ValueError("Gold Revenue quality validation failed")


        # 8. Persist Gold Revenue
        revenue_path = GOLD_DIR / "gold_revenue" / f"month={month}"

        df_gold_revenue.write.mode("overwrite").parquet(
            str(revenue_path)
        )

        # 9. Verify persisted output
        df_revenue_check = spark.read.parquet(str(revenue_path))
        written_rows = df_revenue_check.count()

        if written_rows != revenue_quality["total_rows"]:
            raise ValueError("Gold Revenue row count mismatch")

        logger.info("Gold Revenue saved successfully!")
        logger.info("Expected rows: %s", f"{revenue_quality['total_rows']:,}")
        logger.info("Written rows: %s", f"{written_rows:,}")
        logger.info("Columns: %s", len(df_revenue_check.columns))

        # 10. Build Gold Trip Performance
        df_gold_performance = (
            df_silver
            .groupBy("pickup_date", "pu_location_id")
            .agg(
                F.round(
                    F.avg("trip_duration_minutes"), 2
                ).alias("avg_trip_duration_minutes"),
                F.round(
                    F.avg("trip_distance"), 2
                ).alias("avg_trip_distance"),
                F.count("*").alias("total_trips")
            )
        )
        print("\nGold Trip Performance Preview:")
        df_gold_performance.show(10, truncate=False)

        performance_quality = df_gold_performance.agg(
            F.count("*").alias("total_rows"),

            F.sum(F.when(
                F.col("pickup_date").isNull() |
                F.col("pu_location_id").isNull(), 1
            ).otherwise(0)).alias("null_dimension_rows"),

            F.sum(F.when(
                F.col("avg_trip_duration_minutes").isNull() |
                F.col("avg_trip_distance").isNull() |
                F.col("total_trips").isNull(), 1
            ).otherwise(0)).alias("null_metric_rows"),

            F.sum(F.when(
                (F.col("avg_trip_duration_minutes") < 0) |
                (F.col("avg_trip_distance") < 0), 1
            ).otherwise(0)).alias("negative_average_rows"),

            F.sum(F.when(
                F.col("total_trips") <= 0, 1
            ).otherwise(0)).alias("invalid_trip_counts")
        ).first()

        logger.info("Gold Trip Performance Quality:")
        logger.info("%s", performance_quality.asDict())

        if (
            performance_quality["null_dimension_rows"] > 0
            or performance_quality["null_metric_rows"] > 0
            or performance_quality["negative_average_rows"] > 0
            or performance_quality["invalid_trip_counts"] > 0
        ):
            raise ValueError("Gold Trip Performance quality validation failed")

        # 11. Persist Gold Trip Performance
        performance_path = (
            GOLD_DIR / "gold_trip_performance" / f"month={month}"
        )

        df_gold_performance.write.mode("overwrite").parquet(
            str(performance_path)
        )

        # 12. Verify persisted output
        df_performance_check = spark.read.parquet(
            str(performance_path)
        )

        written_rows = df_performance_check.count()

        if written_rows != performance_quality["total_rows"]:
            raise ValueError(
                "Gold Trip Performance row count mismatch"
            )

            logger.info("Gold Trip Performance saved successfully!")
        logger.info(
            "Expected rows: %s",
            f"{performance_quality['total_rows']:,}"
        )
        logger.info("Written rows: %s", f"{written_rows:,}")
        logger.info("Columns: %s", len(df_performance_check.columns))




    except Exception:
        logger.exception(
            f"Gold transformation failed for {month}"
        )
        raise

    finally:
        spark.stop()

    logger.info(
        f"Gold transformation completed successfully for {month}"
    )