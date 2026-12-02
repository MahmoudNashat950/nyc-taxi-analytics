
from pipeline.warehouse import get_postgres_connection
from pipeline.logger import get_logger

logger = get_logger("run_registry")


def record_run_start(run_id, month):
    """Register a new pipeline execution."""
    conn = get_postgres_connection()

    try:
        with conn.cursor() as cur:
           cur.execute(
                    """
                    INSERT INTO pipeline_runs (
                        run_id,
                        source_month,
                        status
                    )
                    VALUES (%s, %s, 'RUNNING')
                    ON CONFLICT (run_id) DO NOTHING
                    """,
                    (run_id, month),
                )

        conn.commit()
        logger.info(
            "Run registered | run_id=%s | month=%s",
            run_id,
            month,
        )

    except Exception:
        conn.rollback()
        logger.exception("Failed to register pipeline run")
        raise

    finally:
        conn.close()


def record_run_finish(run_id, status, error_message=None):
    """Update a pipeline execution with its final status."""
    if status not in ("SUCCESS", "FAILED"):
        raise ValueError(f"Invalid final status: {status}")

    conn = get_postgres_connection()

    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE pipeline_runs
                SET
                    status = %s,
                    completed_at = NOW(),
                    error_message = %s
                WHERE run_id = %s
                """,
                (status, error_message, run_id),
            )

            if cur.rowcount != 1:
                raise ValueError(
                    f"Expected one run record for {run_id}, "
                    f"updated {cur.rowcount}"
                )

        conn.commit()
        logger.info(
            "Run status updated | run_id=%s | status=%s",
            run_id,
            status,
        )

    except Exception:
        conn.rollback()
        logger.exception("Failed to update pipeline run status")
        raise

    finally:
        conn.close()


def get_unprocessed_months(available_months: list[str]) -> list[str]:
    """
    Return available months without a successful pipeline run.
    """
    if not available_months:
        return []

    conn = get_postgres_connection()

    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT DISTINCT source_month
                FROM pipeline_runs
                WHERE status = 'SUCCESS'
                  AND source_month = ANY(%s)
                """,
                (available_months,),
            )

            processed_months = {
                row[0] for row in cur.fetchall()
            }

        pending_months = [
            month
            for month in available_months
            if month not in processed_months
        ]

        logger.info(
            "Month discovery | available=%s | processed=%s | pending=%s",
            len(available_months),
            len(processed_months),
            len(pending_months),
        )

        return pending_months

    finally:
        conn.close()
