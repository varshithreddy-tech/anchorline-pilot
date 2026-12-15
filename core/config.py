import json
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def load_env():
    """Load .env for local runs (Vercel injects real env vars)."""
    p = ROOT / ".env"
    if p.exists():
        for line in p.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


load_env()


def env(name, default=""):
    return (os.environ.get(name) or default).strip()


def rules_from() -> str:
    """Accepted rule-change sender (TEST_RULES_FROM only overrides during email tests)."""
    return (env("TEST_RULES_FROM") or env("RULES_FROM") or "squad_1@pg27.mesaschool.co").lower()


def report_to_default() -> str:
    return env("REPORT_TO", "squad_1@pg27.mesaschool.co")


def defaults() -> dict:
    return json.loads((ROOT / "config" / "settings_defaults.json").read_text())


def families() -> dict:
    return json.loads((ROOT / "config" / "families.json").read_text())


# $ per 1M tokens (Google list price; editable)
MODEL_PRICES = {
    "gemini-2.5-flash": (0.30, 2.50),
    "gemini-2.5-pro": (1.25, 10.00),
    "gemini-2.5-flash-lite": (0.10, 0.40),
    # estimates for the 3.x models (editable): the API does not return prices
    "gemini-3.5-flash-lite": (0.10, 0.40),
    "gemini-3.5-flash": (0.30, 2.50),
    "gemini-3.8-flash": (0.30, 2.50),
}
HOSTING_COST_PER_DAY = float(env("HOSTING_COST_PER_DAY", "0") or 0)  # Vercel Hobby + Neon free = 0
RUN_BUDGET_SECONDS = float(env("RUN_BUDGET_SECONDS", "240") or 240)
