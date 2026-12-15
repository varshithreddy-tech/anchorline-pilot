"""Step 4: run every source once and print the table."""
from datetime import datetime, timedelta, timezone
from core import config
from storage.db import init_db, session
from news import sources
init_db()
with session() as s:
    stats = sources.fetch_all(s, datetime.now(timezone.utc) - timedelta(hours=24))
    dups = sources.dedupe_recent(s)
print(f"{'source':16}{'fetched':>8}{'w/ticker':>9}{'new':>5}  failures")
for r in stats:
    print(f"{r['source']:16}{r['fetched']:>8}{r['with_ticker']:>9}{r['new']:>5}  {r['failure']}")
print("duplicates marked:", dups)
