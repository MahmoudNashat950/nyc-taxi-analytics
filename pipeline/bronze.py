
from pathlib import Path
from urllib.request import urlretrieve
from datetime import datetime
import pyarrow.parquet as pq
from pipeline.logger import get_logger


logger = get_logger("bronze")

BASE_DIR = Path(__file__).resolve().parent.parent

BRONZE_DIR = BASE_DIR / "data" / "bronze"

ZONE_LOOKUP_PATH = BRONZE_DIR / "taxi_zone_lookup.csv"

TRIP_DATA_URL_TEMPLATE = (
    "https://d37ci6vzurychx.cloudfront.net/"
    "trip-data/yellow_tripdata_{month}.parquet"
)

ZONE_LOOKUP_URL = (
    "https://d37ci6vzurychx.cloudfront.net/misc/taxi_zone_lookup.csv"
)


def validate_month(month: str):
    try:
        datetime.strptime(month, "%Y-%m")
    except ValueError:
        raise ValueError(
            f"Invalid month: {month}. Expected format: YYYY-MM"
        )

def is_valid_parquet(file_path: Path) -> bool:
    try:
        parquet_file = pq.ParquetFile(file_path)

        if parquet_file.metadata.num_rows == 0:
            logger.warning("Parquet file contains zero rows: %s", file_path)
            return False

        return True

    except Exception:
        logger.warning("Invalid or corrupted Parquet file: %s", file_path)
        return False
def download_trip_data(month: str):
    validate_month(month)

    BRONZE_DIR.mkdir(parents=True, exist_ok=True)

    target_path = BRONZE_DIR / f"yellow_tripdata_{month}.parquet"

    # Skip download if the file already exists
    if target_path.exists():
        if is_valid_parquet(target_path):
            logger.info("Valid existing trip data found. Skipping download: %s", target_path)
            return target_path

        logger.warning("Existing trip data is invalid. Removing: %s", target_path)
        target_path.unlink()

    url = TRIP_DATA_URL_TEMPLATE.format(month=month)

    logger.info(f"Downloading NYC Yellow Taxi data for {month}")

    temp_path = target_path.with_suffix(".parquet.tmp")

    try:
        urlretrieve(url, temp_path)

        if temp_path.stat().st_size == 0:
            raise ValueError("Downloaded file is empty")

        temp_path.replace(target_path)

    except Exception:
        if temp_path.exists():
            temp_path.unlink()

        logger.exception(
            f"Failed to download trip data for {month}"
        )
        raise

    logger.info(f"Trip data download completed: {target_path}")

    return target_path


def download_zone_lookup():
    BRONZE_DIR.mkdir(parents=True, exist_ok=True)

    target_path = ZONE_LOOKUP_PATH

    # Skip download if the reference file already exists
    if target_path.exists() and target_path.stat().st_size > 0:
        logger.info(f"Zone lookup already exists: {target_path}")
        return target_path

    temp_path = target_path.with_suffix(".csv.tmp")

    logger.info("Downloading NYC Taxi Zone Lookup")

    try:
        urlretrieve(ZONE_LOOKUP_URL, temp_path)

        if temp_path.stat().st_size == 0:
            raise ValueError("Downloaded zone lookup is empty")

        temp_path.replace(target_path)

    except Exception:
        if temp_path.exists():
            temp_path.unlink()

        logger.exception("Failed to download zone lookup")
        raise

    logger.info(f"Zone lookup downloaded: {target_path}")

    return target_path


def ingest_bronze(month: str):
    logger.info(f"Starting Bronze ingestion for {month}")

    try:
        trip_data_path = download_trip_data(month)
        zone_lookup_path = download_zone_lookup()

    except Exception:
        logger.exception(
            f"Bronze ingestion failed for {month}"
        )
        raise

    logger.info(
        f"Bronze ingestion completed successfully for {month}"
    )

    return {
        "month": month,
        "trip_data_path": str(trip_data_path),
        "zone_lookup_path": str(zone_lookup_path)
    }
