
import sys
import time
import uuid
import argparse
from pipeline.bronze import ingest_bronze
from pipeline.silver import transform_silver
from pipeline.gold import build_gold
from pipeline.warehouse import (
    get_existing_gold_event_dates,
    build_fact_batches_for_dates,
    load_monthly_fact_batches,
    load_dimensions,
)
from pipeline.run_registry import (
    record_run_start,
    record_run_finish,
)
from pipeline.discovery import (
    discover_available_months,
    discover_latest_remote_month,
)

from pipeline.bronze import validate_month
from pipeline.run_registry import get_unprocessed_months
from pipeline.logger import get_logger


logger = get_logger("pipeline")


def run_monthly_pipeline(month: str):
    """
    Execute the complete monthly NYC Taxi data pipeline
    with run tracking and execution monitoring.
    """

    run_id = str(uuid.uuid4())


    pipeline_start = time.perf_counter()

    logger.info(
        "PIPELINE STARTED | run_id=%s | month=%s",
        run_id,
        month,
    )

    try:
        record_run_start(run_id, month)

        old_event_dates = get_existing_gold_event_dates(month)

        logger.info(
            "Captured %s existing event dates before processing %s",
            len(old_event_dates),
            month
        )

        stages = [
            ("BRONZE", lambda: ingest_bronze(month)),
            ("SILVER", lambda: transform_silver(month)),
            ("GOLD", lambda: build_gold(month)),
        ]

        for stage_name, stage_function in stages:
            stage_start = time.perf_counter()

            logger.info(
                "STAGE STARTED | run_id=%s | stage=%s",
                run_id,
                stage_name,
            )

            stage_function()

            stage_duration = time.perf_counter() - stage_start

            logger.info(
                "STAGE COMPLETED | run_id=%s | stage=%s | duration_seconds=%.2f",
                run_id,
                stage_name,
                stage_duration,
            )


        new_event_dates = get_existing_gold_event_dates(month)

        affected_dates = sorted(
            set(old_event_dates) | set(new_event_dates)
        )
        if not affected_dates:
            raise ValueError(
                f"No affected Gold event dates found for {month}"
            )

        logger.info(
            "Affected event dates identified | old=%s | new=%s | affected=%s",
            len(old_event_dates),
            len(new_event_dates),
            len(affected_dates)
        )
        stage_start = time.perf_counter()

        logger.info(
            "WAREHOUSE PREPARATION STARTED | run_id=%s",
            run_id,
        )

        batches = build_fact_batches_for_dates(affected_dates)

        logger.info(
            "WAREHOUSE PREPARATION COMPLETED | run_id=%s | batches=%d",
            run_id,
            len(batches),
        )

        load_dimensions(month)
        load_monthly_fact_batches(batches)

        warehouse_duration = time.perf_counter() - stage_start

        logger.info(
            "WAREHOUSE LOADING COMPLETED | run_id=%s | duration_seconds=%.2f",
            run_id,
            warehouse_duration,
        )

        total_duration = time.perf_counter() - pipeline_start

        logger.info(
            "PIPELINE SUCCEEDED | run_id=%s | month=%s | duration_seconds=%.2f",
            run_id,
            month,
            total_duration,
        )

        record_run_finish(run_id, "SUCCESS")

    except Exception:
        total_duration = time.perf_counter() - pipeline_start

        logger.exception(
            "PIPELINE FAILED | run_id=%s | month=%s | duration_seconds=%.2f",
            run_id,
            month,
            total_duration,
        )

        try:
                 record_run_finish(run_id, "FAILED", str(sys.exc_info()[1]))
        except Exception:
                logger.exception("Could not update pipeline run status")

        raise


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="NYC Taxi Data Engineering Pipeline"
    )

    parser.add_argument(
        "month",
        nargs="?",
        help="Specific month to process (YYYY-MM)",
    )

    mode = parser.add_mutually_exclusive_group()

    mode.add_argument(
    "--new",
    action="store_true",
    help="Discover and process the latest available remote month",
    )
    mode.add_argument(
        "--latest",
        action="store_true",
        help="Process the latest unprocessed month",
    )

    mode.add_argument(
        "--all",
        action="store_true",
        help="Process all unprocessed months",
    )

    args = parser.parse_args()

    if args.month:
        validate_month(args.month)
        run_monthly_pipeline(args.month)

    elif args.new:
        remote_month = discover_latest_remote_month()
        pending_months = get_unprocessed_months([remote_month])

        if not pending_months:
            logger.info(
                "Latest remote month %s is already processed.",
                remote_month,
            )
        else:
            logger.info("Processing new remote month: %s", remote_month)
            run_monthly_pipeline(remote_month)


    elif args.latest or args.all:
        available_months = discover_available_months()
        pending_months = get_unprocessed_months(available_months)

        if not pending_months:
            logger.info("No unprocessed months found. Pipeline is up to date.")

        elif args.latest:
            latest_month = pending_months[-1]
            logger.info("Processing latest unprocessed month: %s", latest_month)
            run_monthly_pipeline(latest_month)

        else:
            for month in pending_months:
                run_monthly_pipeline(month)

    else:
        parser.error("Specify a month, --new, --latest, or --all")