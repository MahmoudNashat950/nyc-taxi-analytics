
from pathlib import Path
import sys
import uuid
import json
import subprocess
from datetime import datetime ,timedelta
from airflow.exceptions import AirflowSkipException
import pendulum
from airflow.sdk import dag, task, get_current_context, Param
from airflow.task.trigger_rule import TriggerRule


# Project configuration
PROJECT_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PROJECT_ROOT))

DOCKER_IMAGE = "nyc-taxi-pipeline:1.1"
DOCKER_NETWORK = "nyc-taxi-network"
DOCKER_CONTAINER = "nyc-taxi-postgres"

DOCKER_ENV_FILE = Path.home() / ".nyc-taxi-docker.env"
DATA_DIR = PROJECT_ROOT / "data"


from pipeline.run_registry import (
    record_run_start,
    record_run_finish,
    get_unprocessed_months,
)


def get_month():
    context = get_current_context()
    dag_run = context.get("dag_run")

    conf = (dag_run.conf or {}) if dag_run else {}
    month = conf.get("month") or context["params"].get("month")

    if not month:
        month = context["logical_date"].strftime("%Y-%m")

    try:
        datetime.strptime(month, "%Y-%m")
    except (ValueError, TypeError):
        raise ValueError(
            f"Invalid month: {month}. Expected YYYY-MM."
        )

    return month


def discover_available_months():
    """Find available monthly taxi data files in Bronze."""

    files = DATA_DIR / "bronze"

    months = sorted(
        path.stem.removeprefix("yellow_tripdata_")
        for path in files.glob("yellow_tripdata_*.parquet")
    )

    return [
        month for month in months
        if len(month) == 7
    ]


def run_docker_stage(stage, month, old_event_dates=None):
    """Run one pipeline stage inside the Docker container."""

    command = [
        "docker", "run", "--rm",
        "--network", DOCKER_NETWORK,
        "--env-file", str(DOCKER_ENV_FILE),
        "-e", f"PG_HOST={DOCKER_CONTAINER}",
        "-e", "PG_PORT=5432",
        "-v", f"{DATA_DIR}:/app/data",
        "--entrypoint", "python",
        DOCKER_IMAGE,
        "-m", "pipeline.stage_runner",
        "--stage", stage,
        "--month", month,
    ]

    if old_event_dates:
        command.extend(["--old-event-dates", *old_event_dates])

    print(f"Starting Docker stage: {stage}")

    try:
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            check=True,
        )
    except subprocess.CalledProcessError as exc:
        raise RuntimeError(
            f"Docker stage '{stage}' failed.\n"
            f"STDOUT:\n{exc.stdout}\n"
            f"STDERR:\n{exc.stderr}"
        ) from exc

    if result.stdout:
        print(result.stdout)

    if result.stderr:
        print(result.stderr)

    # Extract machine-readable result from Stage Runner
    for line in result.stdout.splitlines():
        if line.startswith("STAGE_RESULT_JSON="):
            return json.loads(
                line.removeprefix("STAGE_RESULT_JSON=")
            )

    return {}


@dag(
    dag_id="nyc_taxi_monthly_pipeline",
    schedule=timedelta(days=1),
    start_date=pendulum.datetime(2026, 8, 1, tz="UTC"),
    catchup=False,
    default_args={
        "retries": 1,
        "email": ["mahmoudnashat801@gmail.com"],
        "email_on_failure": True,
        "email_on_retry": False,
    },
    tags=["nyc-taxi", "data-engineering"],
    params={
        "month": Param(
            None,
            type=["null", "string"],
            title="Processing Month",
            description="Enter the month in YYYY-MM format.",
            pattern=r"^\d{4}-(0[1-9]|1[0-2])$",
        ),
    },
)
def nyc_taxi_monthly_pipeline():

    @task
    def discover_month():
        context = get_current_context()
        dag_run = context.get("dag_run")

        conf = (dag_run.conf or {}) if dag_run else {}
        requested_month = conf.get("month")

        # Manual trigger: use the requested month
        if requested_month:
            try:
                datetime.strptime(requested_month, "%Y-%m")
            except (ValueError, TypeError):
                raise ValueError(
                    f"Invalid month: {requested_month}. Expected YYYY-MM."
                )

            available_months = discover_available_months()

            if requested_month not in available_months:
                raise ValueError(
                    f"No Bronze data found for {requested_month}"
                )

            print(f"Manual processing requested: {requested_month}")
            return requested_month

        # Scheduled trigger: discover unprocessed months
        available_months = discover_available_months()
        pending_months = get_unprocessed_months(available_months)

        if not pending_months:
            raise AirflowSkipException(
                "No new months available for processing."
            )

        selected_month = pending_months[0]

        print(f"Automatically selected month: {selected_month}")

        return selected_month

    @task
    def start_run(month: str):
        context = get_current_context()

        airflow_run_id = context["dag_run"].run_id

        run_id = str(
            uuid.uuid5(
                uuid.NAMESPACE_URL,
                f"nyc_taxi_monthly_pipeline:{airflow_run_id}",
            )
        )

        record_run_start(run_id, month)

        print(
            f"Pipeline run registered | run_id={run_id} | month={month}"
        )

        return {
            "month": month,
            "run_id": run_id,
        }

    @task
    def bronze(run_data: dict):
        result = run_docker_stage(
            stage="bronze",
            month=run_data["month"],
        )

        return {
            **run_data,
            "old_event_dates": result.get("old_event_dates", []),
        }

    @task
    def silver(data: dict):
        run_docker_stage(
            stage="silver",
            month=data["month"],
        )
        return data

    @task
    def gold(data: dict):
        run_docker_stage(
            stage="gold",
            month=data["month"],
        )
        return data

    @task
    def warehouse(data: dict):
        run_docker_stage(
            stage="warehouse",
            month=data["month"],
            old_event_dates=data["old_event_dates"],
        )

        print(
            f"Warehouse loading completed for {data['month']}"
        )

        return data

    @task
    def validation(data: dict):
        run_docker_stage(
            stage="validation",
            month=data["month"],
        )

        return {"status": "SUCCESS"}

    @task(trigger_rule=TriggerRule.ALL_DONE)
    def finalize_run():
        context = get_current_context()
        ti = context["ti"]

        run_data = ti.xcom_pull(task_ids="start_run")

        if not run_data:
            print("No run data found. Skipping finalization.")
            return

        run_id = run_data["run_id"]

        validation_result = ti.xcom_pull(
            task_ids="validation"
        )

        if (
            validation_result
            and validation_result.get("status") == "SUCCESS"
        ):
            record_run_finish(run_id, "SUCCESS")
            print(
                f"Pipeline completed successfully | run_id={run_id}"
            )
        else:
            error_message = (
                "Pipeline validation did not complete successfully."
            )
            record_run_finish(
                run_id,
                "FAILED",
                error_message,
            )
            print(error_message)

    selected_month = discover_month()
    run_data = start_run(selected_month)

    bronze_result = bronze(run_data)
    silver_result = silver(bronze_result)
    gold_result = gold(silver_result)
    warehouse_result = warehouse(gold_result)
    validation_result = validation(warehouse_result)

    finalize_result = finalize_run()

    validation_result >> finalize_result


nyc_taxi_monthly_pipeline()
