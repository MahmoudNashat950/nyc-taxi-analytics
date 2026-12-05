# NYC Taxi Analytics – End-to-End Data Engineering Project

An end-to-end data engineering project built around NYC TLC Yellow Taxi trip records. The project includes two implementations: an Azure-based batch analytics platform and a local, containerized monthly data pipeline.

## Project Overview

The project transforms raw NYC Yellow Taxi trip records into analytics-ready datasets and a dimensional data warehouse. It supports analysis of taxi demand, revenue, trip performance, and geographic patterns.

### Implementations

| Implementation | Period | Main Technologies |
|---|---|---|
| Azure Data Platform | August 2026 | ADLS Gen2, Databricks, PySpark, ADF, Azure SQL |
| Local Data Pipeline | January–September 2026 | Python, PySpark, Airflow, Docker, PostgreSQL |
| Analytics | January–September 2026 | Power BI |

## Architecture
<img width="1585" height="773" alt="image" src="https://github.com/user-attachments/assets/3f6c8ce5-4e02-4627-a90b-f38fc5ff3c4f" />

<img width="1800" height="1050" alt="image" src="https://github.com/user-attachments/assets/b862b3a4-072c-4f57-b887-da118a789665" />





### 1. Azure Implementation

```text
NYC TLC Yellow Taxi Data
          |
          v
Azure Data Lake Storage Gen2
       Bronze
          |
          v
Azure Databricks / PySpark
    Cleaning & Validation
          |
          v
        Silver
          |
          v
    Gold Aggregations
          |
          v
   Azure Data Factory
          |
          v
    Azure SQL Database
      Star Schema
```

### 2. Local Implementation

```text
NYC TLC Monthly Parquet Files
             |
             v
       Bronze Layer
             |
             v
      Silver Layer
   Cleaning & Validation
             |
             v
       Gold Layer
    Business Aggregations
             |
             v
       PostgreSQL
     Dimensional Model
             |
             v
         Power BI

       Orchestration:
        Apache Airflow
             |
       Docker Containers
```

## Dataset

Source: [NYC Taxi & Limousine Commission (TLC)](https://www.nyc.gov/site/tlc/about/tlc-trip-record-data.page)

- Yellow Taxi Trip Records.
- Taxi Zone Lookup dataset.
- Azure implementation: August 2026.
- Local implementation: January–September 2026.

## Technology Stack

**Data Engineering**
- Python
- SQL
- Apache Spark / PySpark
- Parquet

**Cloud**
- Azure Data Lake Storage Gen2
- Azure Databricks
- Azure Data Factory
- Azure SQL Database

**Local Infrastructure**
- Apache Airflow
- PostgreSQL
- Docker & Docker Compose

**Analytics & Development**
- Power BI
- Git & GitHub

## Azure Implementation Results

### Data Processing

| Layer | Records |
|---|---:|
| Raw Bronze | 3,336,716 |
| Silver | 3,336,706 |

Silver processing includes:
- Schema and data type standardization.
- Trip duration and analytical column derivation.
- Invalid timestamp quarantine.
- Exact duplicate removal.
- Data quality flags for suspicious distance and financial values.

### Gold Aggregations

| Dataset | Rows | Grain |
|---|---:|---|
| Demand | 99,579 | Date + Hour + Pickup Zone |
| Revenue | 7,442 | Date + Pickup Zone |
| Trip Performance | 7,442 | Date + Pickup Zone |

### Azure SQL Star Schema

| Table | Rows |
|---|---:|
| DimDate | 31 |
| DimZone | 265 |
| DimHour | 24 |
| FactDailyZoneMetrics | 7,430 |
| FactHourlyDemand | 99,566 |

Both fact tables passed referential-integrity validation with zero unmatched dimension keys.

## Local Implementation Results

The local pipeline processes monthly Yellow Taxi data from January through September 2026.

### Warehouse Tables

| Table | Rows |
|---|---:|
| DimDate | 280 |
| DimZone | 265 |
| DimHour | 24 |
| FactDailyZoneMetrics | 66,022 |
| FactHourlyDemand | 996,043 |

**Validation results:**
- Daily and hourly fact tables have unique dimensional grains.
- Daily and hourly trip totals reconcile to 33,579,370.
- No invalid dimension references were found in the fact tables.

## Power BI Dashboard

The dashboard provides an analytical view of taxi operations from January to September 2026.

Key metrics and visualizations include:
- Total Trips
- Total Revenue
- Average Revenue per Trip
- Average Trip Duration
- Average Trip Distance
- Hourly Taxi Demand
- Daily Trips Trend
- Trips by Borough
- Top 10 Pickup Zones
- Revenue by Borough
- Monthly Revenue and Trips Comparison

## Repository Structure

```text
.
├── airflow_home/
│   └── dags/
├── pipeline/
│   ├── bronze/
│   ├── silver/
│   ├── gold/
│   ├── warehouse/
│   └── validation/
├── notebooks/
├── docs/
├── Data contract/
├── Dockerfile
├── docker-compose.yml
├── load_to_postgres.py
├── requirements.txt
└── README.md
```

## Local Setup & Execution

### Prerequisites

- Python 3.12
- Docker and Docker Compose
- Java 17 (for local PySpark execution)

### 1. Clone the Repository

```bash
git clone https://github.com/MahmoudNashat950/nyc-taxi-analytics.git
cd nyc-taxi-analytics
```

### 2. Configure Environment Variables

Set the PostgreSQL password before starting the database:

```bash
export PG_PASSWORD="your_password"
```

Configure the pipeline's PostgreSQL connection variables as required by the project configuration. Do not commit credentials or environment files.

### 3. Start PostgreSQL

```bash
docker compose up -d postgres
```

### 4. Install Python Dependencies

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

### 5. Run the Pipeline

Process a specific month:

```bash
python -m pipeline.run 2026-08
```

Process the latest unprocessed month:

```bash
python -m pipeline.run --latest
```

Process all unprocessed months:

```bash
python -m pipeline.run --all
```

Discover and process the latest available remote month:

```bash
python -m pipeline.run --new
```

### 6. Orchestration

The local implementation includes an Apache Airflow DAG for orchestrating the pipeline stages. Refer to the project documentation for the Airflow setup and execution details.

## Documentation

- [Architecture](docs/architecture.md)
- [Data Quality Report](docs/data-quality-report.md)
- [Star Schema](docs/star-schema.md)
- [Pipeline Runbook](docs/pipeline-runbook.md)
- [Silver Data Contract](Data%20contract/data-dictionary/silver-data-contract.md)

## Project Status

- [x] Azure Bronze, Silver, and Gold processing.
- [x] Azure SQL dimensional model.
- [x] Azure Data Factory orchestration.
- [x] Local monthly PySpark pipeline.
- [x] PostgreSQL dimensional warehouse.
- [x] Airflow orchestration.
- [x] Data quality and warehouse validation.
- [x] Power BI dashboard.

## Security & Deployment Notes

- No credentials or access keys should be committed to the repository.
- The local implementation runs using Docker and local services.
- The Azure implementation is a separate cloud-based implementation.
- The local implementation is not presented as an Azure deployment.

## Author

**Mahmoud Nashaat**

GitHub: [MahmoudNashat950](https://github.com/MahmoudNashat950)
