# NYC Taxi Analytics Dashboard

An interactive Streamlit application for exploring the local NYC Yellow Taxi
analytics exports. It is scoped by default to the local pipeline's
January–September 2026 reporting period and uses the local Gold data, not the
separate Azure August-only SQL staging exports.

## Features

- Executive KPI cards for trips, revenue, average revenue per trip, and weighted
  average duration and distance.
- Monthly revenue and daily trip trends, hourly demand, trips by borough, top
  pickup zones, and revenue by borough.
- Shared pickup-date, borough, and pickup-zone filters with a compact all-zones
  toggle and reset, retained across all pages.
- Persistent light/dark theme toggle, defaulting to the NYC Taxi yellow-on-black
  dark theme.
- Responsive layouts for charts and KPI cards, plus filtered daily-zone records
  and CSV download.
- Data quality status for fact grains, dimension joins, and daily/hourly
  reconciliation, with source coverage and metric definitions.
- A Groq-powered analytics assistant with suggested questions and readable
  calculation evidence from local Pandas operations.

## Data sources and metric definitions

The dashboard accepts either plain `.csv` files or gzip-compressed `.csv.gz`
files in `dashboard/data/`. Keep exactly one format for each basename; the
loader reports an error if both variants exist. The packaged exports use gzip:

| Export | Grain |
|---|---|
| `dimdate.csv` / `dimdate.csv.gz` | One row per date represented in the facts |
| `dimhour.csv` / `dimhour.csv.gz` | One row per pickup hour |
| `dimzone.csv` / `dimzone.csv.gz` | One row per pickup location |
| `factdailyzonemetrics.csv` / `factdailyzonemetrics.csv.gz` | Date + pickup location |
| `facthourlydemand.csv` / `facthourlydemand.csv.gz` | Date + pickup hour + pickup location |

The checked-in dashboard exports are derived from the local pipeline's monthly
Gold Parquet datasets. Their facts are consolidated to the warehouse grain
before export: overlapping date/location/hour keys across month partitions are
summed rather than dropped. The zone and hour dimensions come from the local
reference dimensions in `data/sql_staging/`; the date dimension is built from
the dates represented in the local Gold facts. The August-only fact tables in
that staging folder are not used.

Trips and total revenue are additive. Average revenue per trip is calculated as
filtered total revenue divided by filtered trips. Duration and distance are
weighted by trip counts from daily-zone averages; since the source Gold
averages are rounded to two decimal places, those two KPIs are weighted
estimates, not exact trip-level averages.

The default date selection is January 1–September 30, 2026. The current source
exports contain 33,579,370 trips in total, of which 25 have pickup dates
outside that reporting window. These trips are excluded by default and can be
included by extending the date filter. The data-quality section surfaces the
source date coverage and the number of out-of-window trips. The August-only
tables under `data/sql_staging/` are not used as the dashboard's reporting
dataset.

## Architecture

```text
Local pipeline Gold Parquet
          |
          +--> daily revenue + performance (re-aggregated at date/zone grain)
          +--> hourly demand (re-aggregated at date/hour/zone grain)
          +--> date, hour, and zone dimensions
                         |
                         v
         Compressed CSV exports in dashboard/data/
                         |
                         v
       Streamlit app: joins, validation, filters, charts
```

The dashboard is read-only and does not change the ETL pipeline or warehouse.
CSV data is loaded once per Streamlit process and cached with `st.cache_data`.

## AI Assistant

The assistant uses Groq's OpenAI-compatible API to select one predefined
analytics operation.
The app validates that function name and calculates results with read-only
pandas aggregations over the loaded CSV DataFrames; it never executes
model-generated SQL or Python. The model receives the actual table schema,
relationships, fact grains, metric rules, and active filter scope. Only
aggregated evidence is sent for answer phrasing, not trip-level rows. Chat
history is stored in the Streamlit session.

Supported operations cover KPI summaries, borough and zone rankings and
comparisons, daily trends, monthly revenue, hourly demand, data quality, metric
definitions, and warehouse structure. Data questions follow the active
date/borough/zone filters; schema and data-quality questions describe the
complete exports.

For local development, copy `dashboard/.env.example` to `dashboard/.env` and
set `GROQ_API_KEY`. `GROQ_MODEL` is optional and defaults to
`openai/gpt-oss-120b`. The app uses the OpenAI Python SDK with Groq's compatible
API endpoint. It reads the environment variable first and also accepts the same
key from Streamlit secrets for Community Cloud. `.env` is ignored by Git; never
commit a real key. Without a configured key, the dashboard still works and the
assistant shows a setup message.

## Installation

Use Python 3.10 or later:

```bash
python -m venv .venv
source .venv/bin/activate
python -m pip install -r dashboard/requirements.txt
```

On Windows PowerShell, activate the environment with:

```powershell
.\.venv\Scripts\Activate.ps1
```

## Run locally

From the repository root:

```bash
streamlit run dashboard/app.py
```

Run the assistant's offline tests with:

```bash
python -m unittest dashboard.test_assistant
```

The application expects all five exports in `dashboard/data/`; each basename
may be plain or gzip-compressed. If an export is missing or fails the
data-contract checks, it displays an explicit validation error rather than
rendering partial or misleading results.

## Streamlit Community Cloud deployment

1. Push the repository, including `dashboard/app.py`, `dashboard/requirements.txt`,
   and all five files in `dashboard/data/`, to a public or authorized GitHub repo.
2. In Streamlit Community Cloud, create an app from that repository and set the
   main file path to `dashboard/app.py`.
3. Configure the app to install `dashboard/requirements.txt` as its dependency
   file (or mirror these dashboard dependencies in the repository-root
   `requirements.txt` if the deployment setup only reads a root-level file).
4. In the app's **Secrets** settings, add `GROQ_API_KEY = "your-groq-key"` and,
   optionally, `GROQ_MODEL = "openai/gpt-oss-120b"`. Do not add secrets to Git.
5. Deploy. The dashboard reads its bundled CSV exports; only the optional AI
   Assistant requires the Groq API credential.
