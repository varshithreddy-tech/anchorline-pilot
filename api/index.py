"""FastAPI app: dashboard pages + POST /api/run (cron-protected). Vercel entrypoint."""
import hmac
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from fastapi import FastAPI, Header, HTTPException, Query, Request  # noqa: E402
from fastapi.responses import HTMLResponse, JSONResponse  # noqa: E402
from fastapi.templating import Jinja2Templates  # noqa: E402

from core import config  # noqa: E402
from core.config import env  # noqa: E402

app = FastAPI(title="Anchorline pilot", docs_url=None, redoc_url=None)
templates = Jinja2Templates(directory=str(ROOT / "templates"))
JOBS = ("preopen", "open", "intraday", "close")


def _fmt_dt(v):
    return v.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC") if v else ""


templates.env.filters["dt"] = _fmt_dt
templates.env.filters["money"] = lambda v: "-" if v is None else f"${v:,.2f}"
templates.env.filters["pct"] = lambda v: "-" if v is None else f"{v:+.2f}%"


def _db():
    from storage.db import init_db
    init_db()


@app.get("/health")
def health():
    return {"ok": True, "paper_only": True}


@app.api_route("/api/run", methods=["POST", "GET"])
def run(job: str = Query(...), force: int = 0, x_cron_secret: str = Header(default=""), authorization: str = Header(default="")):
    secret = env("CRON_SECRET")
    supplied = x_cron_secret or authorization.removeprefix("Bearer ").strip()
    if not secret or not hmac.compare_digest(secret, supplied):
        raise HTTPException(status_code=401, detail="bad or missing cron secret")
    if job not in JOBS:
        raise HTTPException(status_code=400, detail=f"job must be one of {JOBS}")
    from core.engine import run_job
    try:
        return JSONResponse(run_job(job, force=bool(force)))
    except Exception as e:  # noqa: BLE001
        return JSONResponse({"job": job, "status": "error", "error": f"{type(e).__name__}: {e}"[:400]}, status_code=500)


def _fb_call(fn, *args):
    from storage.db import session
    _db()
    try:
        with session() as s:
            return JSONResponse(fn(s, *args))
    except Exception as e:  # noqa: BLE001
        return JSONResponse({"ok": False, "error": f"Something went wrong: {type(e).__name__}: {e}"[:300]}, status_code=200)


@app.post("/api/feedback/check")
async def fb_check(request: Request):
    from core import feedback
    b = await request.json()
    return _fb_call(feedback.check_override, int(b.get("candidate_id", 0)), str(b.get("reason", "")))


@app.post("/api/feedback/decide")
async def fb_decide(request: Request):
    from core import feedback
    b = await request.json()
    return _fb_call(feedback.decide_override, int(b.get("feedback_id", 0)), bool(b.get("buy")))


@app.post("/api/feedback/flag")
async def fb_flag(request: Request):
    from core import feedback
    b = await request.json()
    return _fb_call(feedback.flag_trade, int(b.get("trade_id", 0)), str(b.get("reason", "")), str(b.get("category", "")), bool(b.get("sell_now")))


def _page(request: Request, name: str, **ctx):
    ctx.update(request=request, paper_banner="PAPER TRADING PILOT — no real money")
    return templates.TemplateResponse(request, name, ctx)


@app.get("/", response_class=HTMLResponse)
def index(request: Request):
    from api import views
    _db()
    return _page(request, "index.html", families=config.families()["families"], **views.home())


@app.get("/karthik", response_class=HTMLResponse)
def karthik(request: Request):
    from api import views
    _db()
    return _page(request, "karthik.html", **views.karthik())


@app.get("/candidates", response_class=HTMLResponse)
def candidates(request: Request, day: str = "", decision: str = ""):
    from api import views
    _db()
    return _page(request, "candidates.html", **views.candidates(day, decision))


@app.get("/family/{family_id}", response_class=HTMLResponse)
def family(request: Request, family_id: str):
    from api import views
    _db()
    ctx = views.family(family_id)
    if ctx is None:
        raise HTTPException(404, "unknown family")
    return _page(request, "family.html", **ctx)


@app.get("/anand", response_class=HTMLResponse)
def anand(request: Request):
    from api import views
    _db()
    return _page(request, "anand.html", **views.anand())


