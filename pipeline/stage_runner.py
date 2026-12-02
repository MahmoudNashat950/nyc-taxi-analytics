from datetime import datetime, date
import argparse
import json
from pipeline.bronze import ingest_bronze
from pipeline.silver import transform_silver
from pipeline.gold import build_gold
from pipeline.warehouse import (
    get_existing_gold_event_dates,
    get_gold_event_dates,
    build_fact_batches_for_dates,
    load_monthly_fact_batches,
    load_dimensions,
)
from pipeline.validation import validate_warehouse
from pipeline.logger import get_logger

logger = get_logger("stage_runner")

def validate_month(month: str):
    try:
        parsed = datetime.strptime(month, "%Y-%m")

        if parsed.strftime("%Y-%m") != month:
            raise ValueError

    except (ValueError, TypeError):
        raise ValueError(
            f"Invalid month: {month}. Expected YYYY-MM."
        )


def run_stage(stage: str, month: str, old_event_dates: list[str] | None = None):
    """Execute one pipeline stage."""
    validate_month(month)
    logger.info("STAGE STARTED | stage=%s | month=%s", stage, month)

    if stage == "bronze":
        old_dates = get_existing_gold_event_dates(month)
        ingest_bronze(month)

        return {
            "old_event_dates": [
                event_date.isoformat() for event_date in old_dates
            ]
        }

    elif stage == "silver":
        transform_silver(month)

    elif stage == "gold":
        build_gold(month)

    elif stage == "warehouse":
        old_dates = {
            date.fromisoformat(value) for value in (old_event_dates or [])
        }

        new_dates = set(get_gold_event_dates(month))
        affected_dates = sorted(old_dates | new_dates)

        if not affected_dates:
            raise ValueError(f"No affected Gold event dates found for {month}")

        batches = build_fact_batches_for_dates(affected_dates)

        load_dimensions(month)
        load_monthly_fact_batches(batches)

        logger.info(
            "Warehouse loading completed | affected_dates=%s",
            len(affected_dates),
        )

    elif stage == "validation":
        validate_warehouse()

    else:
        raise ValueError(f"Unsupported pipeline stage: {stage}")

    logger.info("STAGE COMPLETED | stage=%s | month=%s", stage, month)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="NYC Taxi Pipeline Stage Runner"
    )

    parser.add_argument(
        "--stage",
        required=True,
        choices=["bronze", "silver", "gold", "warehouse", "validation"],
    )

    parser.add_argument(
        "--month",
        required=True,
        help="Processing month in YYYY-MM format",
    )

    parser.add_argument(
        "--old-event-dates",
        nargs="*",
        default=[],
        help="Previous Gold event dates in YYYY-MM-DD format",
    )

    args = parser.parse_args()

    result = run_stage(
    stage=args.stage,
    month=args.month,
    old_event_dates=args.old_event_dates,
    )

    if result is not None:
         print("STAGE_RESULT_JSON=" + json.dumps(result))
