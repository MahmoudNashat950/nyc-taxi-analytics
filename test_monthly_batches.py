from pipeline.warehouse import build_monthly_fact_batches

batches = build_monthly_fact_batches("2026-08")

total_hourly_rows = sum(len(batch[1]) for batch in batches)
total_daily_rows = sum(len(batch[2]) for batch in batches)

total_hourly_trips = sum(
    sum(row[3] for row in batch[1])
    for batch in batches
)

total_daily_trips = sum(
    sum(row[2] for row in batch[2])
    for batch in batches
)

print("DRY RUN — NO DATABASE WRITES")
print("Event dates:", len(batches))
print("Hourly rows:", total_hourly_rows)
print("Daily rows:", total_daily_rows)
print("Hourly trips:", total_hourly_trips)
print("Daily trips:", total_daily_trips)
print("First date key:", batches[0][0])
print("Last date key:", batches[-1][0])
