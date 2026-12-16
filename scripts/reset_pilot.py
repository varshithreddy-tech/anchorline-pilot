"""Reset the pilot database to a clean start. Usage: python scripts/reset_pilot.py --dry-run | --yes
Clears: trades, trust changes, candidates, news items, reports, email log, LLM costs/failures, run logs, snapshots, settings history,
and the news/report counters in kv. Resets every source to its starting trust. KEEPS: code, sector cache (sic:*), ticker cache,
shares cache. Settings version 1 = the committee's CURRENT decided rules (config/settings_defaults.json).
The Message-IDs already in the email log are remembered (kv pre_pilot_message_ids) so build-time test mail is not re-processed."""
import sys, pathlib
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
from sqlalchemy import delete, func, select
from storage.db import init_db, session
from storage.models import (Candidate, EmailMsg, KV, LLMCall, LLMFailure, NewsItem, Report, RunLog, Setting, Snapshot, Source,
                            Trade, TrustChange, now)
from core import config

DRY = "--dry-run" in sys.argv
if not DRY and "--yes" not in sys.argv:
    sys.exit("pass --dry-run or --yes")
init_db()
TABLES = [Trade, TrustChange, Candidate, NewsItem, Report, EmailMsg, LLMCall, LLMFailure, RunLog, Snapshot]
with session() as s:
    print("DRY RUN" if DRY else "RESETTING")
    for m in TABLES:
        print(f"  {m.__tablename__:16} rows {s.execute(select(func.count()).select_from(m)).scalar()}  -> 0")
    print(f"  {'settings':16} rows {s.execute(select(func.count()).select_from(Setting)).scalar()}  -> 1 (version 1 = current committee rules)")
    srcs = s.execute(select(Source)).scalars().all()
    auto = [x for x in srcs if x.auto_added]
    print(f"  sources: {len(srcs)} (reset trust to start_trust; {len(auto)} auto-added outlet sources removed)")
    drop = [k.key for k in s.execute(select(KV)).scalars() if not k.key.startswith(("sic:", "shares:", "tickers", "company_tickers"))]
    print("  kv keys cleared:", drop)
    if DRY:
        print("dry run only: nothing changed"); sys.exit(0)
    ids = [r for r in s.execute(select(EmailMsg.message_id)).scalars()]
    for m in TABLES:
        s.execute(delete(m))
    for x in auto:
        s.delete(x)
    for x in srcs:
        if not x.auto_added:
            x.trust, x.muted, x.trades, x.wins = x.start_trust, False, 0, 0
            x.note = x.note if x.note else ""
    s.execute(delete(Setting))
    s.add(Setting(version=1, values=config.defaults(), changed_keys=[], source="pilot start",
                  note="committee rules at pilot start: score bar 2.5, size tiers 8/6/4%, materiality floor 3, session freshness, 8% cap, 10% cash floor"))
    for k in s.execute(select(KV)).scalars().all():
        if not k.key.startswith(("sic:", "shares:", "tickers", "company_tickers")):
            s.delete(k)
    s.add(KV(key="pre_pilot_message_ids", value={"ids": ids}, updated_at=now()))
    s.commit()
    print("done; remembered", len(ids), "pre-pilot message ids")
