"""Send a test rule-change email to the +anchorline address, trigger the DEPLOYED app's inbox check, show the outcome."""
import sys, time, json, pathlib, httpx
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
from core.config import env
from mail import send
subject, body = sys.argv[1], sys.argv[2]
send.send(env("SYSTEM_EMAIL_INBOX_ADDRESS"), subject, body)
print("sent test email to the +anchorline address")
time.sleep(12)
r = httpx.post(f"{env('APP_URL')}/api/run", params={"job": "intraday", "force": 1}, headers={"X-Cron-Secret": env("CRON_SECRET")}, timeout=290)
d = r.json()
print("deployed run:", d.get("status"), "| inbox:", json.dumps(d.get("detail", {}).get("inbox"))[:400])
