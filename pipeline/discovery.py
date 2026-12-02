from datetime import datetime
from urllib.request import Request, urlopen
from urllib.error import HTTPError

import re
from pathlib import Path

from pipeline.logger import get_logger

logger = get_logger("discovery")

BASE_DIR = Path(__file__).resolve().parent.parent
BRONZE_DIR = BASE_DIR / "data" / "bronze"

MONTH_PATTERN = re.compile(
    r"^yellow_tripdata_(\d{4}-\d{2})\.parquet$"
)


def discover_available_months() -> list[str]:
    """
    Discover available monthly NYC Taxi Bronze files.
    Returns sorted month strings in YYYY-MM format.
    """
    if not BRONZE_DIR.exists():
        raise FileNotFoundError(
            f"Bronze directory not found: {BRONZE_DIR}"
        )

    months = []

    for file_path in BRONZE_DIR.iterdir():
        match = MONTH_PATTERN.match(file_path.name)

        if match and file_path.is_file():
            months.append(match.group(1))

    months = sorted(set(months))

    logger.info(
        "Discovered %s available source months: %s",
        len(months),
        months,
    )

    return months

def discover_latest_remote_month(max_months: int = 24) -> str:
    """
    Find the latest available NYC Yellow Taxi monthly Parquet file.
    Uses HTTP HEAD requests without downloading the data.
    """
    current = datetime.now()

    year = current.year
    month = current.month

    for _ in range(max_months):
        month_str = f"{year}-{month:02d}"

        url = (
            "https://d37ci6vzurychx.cloudfront.net/"
            f"trip-data/yellow_tripdata_{month_str}.parquet"
        )

        request = Request(url, method="HEAD")

        try:
            with urlopen(request, timeout=20) as response:
                if response.status == 200:
                    logger.info(
                        "Latest remote month discovered: %s | size=%s bytes",
                        month_str,
                        response.headers.get("Content-Length"),
                    )
                    return month_str

        except HTTPError as error:
              if error.code not in (403, 404):
                 raise

        logger.info("Remote data not available for %s", month_str)

        # Move to the previous month.
        month -= 1

        if month == 0:
            month = 12
            year -= 1

    raise FileNotFoundError(
        f"No remote monthly data found within the last {max_months} months"
    )