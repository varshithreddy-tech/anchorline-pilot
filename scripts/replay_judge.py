"""Replay the judge on the last 24h of already-shortlisted news (read from Neon, writes only to a local sqlite). Prints failure stats."""
import os, sys, pathlib, collections
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
from core import config  # loads .env
import json
items = json.loads(pathlib.Path(sys.argv[2]).read_text())
os.environ["DATABASE_URL"] = ""
from storage.db import init_db, session
init_db()
from ai import qualify, failures
from core import settings as st
label = sys.argv[1] if len(sys.argv) > 1 else "run"
with session() as s:
    _, cfg = st.current(s)
    forms = qualify.judge(s, items, cfg)
ok = sum(1 for v in forms.values() if v is not None and not hasattr(v, "kind"))
bad = len(items) - ok
print(f"[{label}] items {len(items)} | scored {ok} | FAILED {bad} | failure rate {100*bad/len(items):.1f}%")
print("failure events by kind:", dict(collections.Counter(f['kind'] for f in failures.LOG)))
for f in failures.LOG[:6]:
    print(" -", f["kind"], "| attempt", f["attempt"], "|", f["message"][:160].replace("\n", " "), "| raw:", f["raw"][:140].replace("\n", " "))
