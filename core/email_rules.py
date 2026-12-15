"""Handling of one inbound email (3.5). Security: only RULES_FROM + SPF/DKIM pass may change rules."""
from __future__ import annotations
from dataclasses import dataclass, field

from core import config, rules, settings as settings_store
from mail import inbox
from storage.models import EmailMsg, now

LIST_KEYS = {"banned_sectors", "banned_tickers"}


@dataclass
class Outcome:
    status: str                      # APPLIED PARTIAL REJECTED IGNORED_UNTRUSTED NOT_A_RULE_CHANGE
    applied: dict = field(default_factory=dict)
    rejected: list = field(default_factory=list)   # (what, why)
    handling: str = ""
    new_version: int | None = None
    reply: str = ""
    recheck: bool = False


def is_trusted(msg: inbox.Msg) -> tuple[bool, str]:
    sender = msg.sender.lower()
    if sender != config.rules_from():
        return False, f"sender {sender or '(unknown)'} is not the accepted rules sender"
    dom = sender.split("@")[-1]
    if not inbox.auth_passes(msg.auth_header, dom):
        return False, "SPF/DKIM did not pass for the sender's domain (possible spoof)"
    return True, "sender and SPF/DKIM verified"


def coerce(key: str, value):
    if key in LIST_KEYS:
        if isinstance(value, str):
            value = [value]
        return [str(v).upper() if key == "banned_tickers" else str(v) for v in value]
    if key == "free_text_constraints":
        return [value] if isinstance(value, str) else [str(v) for v in value]
    if key == "pause_trading":
        return value if isinstance(value, bool) else str(value).lower() in ("true", "yes", "1", "on")
    if key == "report_to":
        v = str(value).strip().lower()
        if "@" not in v:
            raise ValueError("not an email address")
        return v
    if key == "report_time":
        h, m = str(value).split(":")
        return f"{int(h):02d}:{int(m):02d}"
    if key in ("max_holding_days", "max_new_trades_per_day"):
        return int(value)
    return float(value)


def evaluate(parsed, current: dict) -> tuple[dict, list]:
    """Split parsed changes into (valid, rejected). Pure: no DB."""
    applied, rejected = {}, []
    for u in parsed.unsafe_requests:
        rejected.append((u.text or "unsafe request", u.why or "breaks a hard safety limit"))
    for c in parsed.changes:
        try:
            v = coerce(c.key, c.value)
        except Exception as e:  # noqa: BLE001
            rejected.append((f"{c.key}={c.value}", f"could not understand the value ({e})"))
            continue
        if c.key in LIST_KEYS or c.key == "free_text_constraints":
            if c.key == "free_text_constraints":
                merged = list(dict.fromkeys(list(current.get(c.key, [])) + v))
            else:
                merged = sorted(set(current.get(c.key, [])) | set(v))
            applied[c.key] = merged
            continue
        ok, why = rules.validate_setting_change(c.key, v)
        if not ok:
            rejected.append((f"{c.key} = {v}", why))
        else:
            applied[c.key] = v
    return applied, rejected


def build_reply(subject: str, applied: dict, rejected: list, version: int | None, trusted_note: str = "") -> str:
    lines = [f"Re: {subject}", ""]
    if applied:
        lines.append(f"Applied from now on (settings version {version}):")
        for k, v in applied.items():
            lines.append(f"  - {k}: {v}")
    else:
        lines.append("No settings were changed.")
    if rejected:
        lines.append("")
        lines.append("Not applied:")
        for what, why in rejected:
            lines.append(f"  - {what} - {why}")
        lines.append("The committee's safety rules (long-only, no margin/options/shorting, paper account only, max 10% per stock, "
                     "cash floor, positions sold within three trading days) override any email.")
    lines += ["", "Open positions are being re-checked against the new rules. This will be confirmed again in the next daily report.",
              "- Anchorline pilot system (paper trading)"]
    return "\n".join(lines)


def process(s, msg: inbox.Msg, parse_fn) -> Outcome:
    """Persists the email row and returns the outcome. parse_fn(subject, body) -> ai.parse_email.Parsed."""
    if s.query(EmailMsg).filter(EmailMsg.message_id == msg.message_id).first():
        return Outcome("DUPLICATE", handling="already processed")
    trusted, why = is_trusted(msg)
    row = EmailMsg(message_id=msg.message_id, sender=msg.sender, subject=msg.subject, body=msg.body[:4000],
                   received_at=msg.received_at or now(), auth_result=why)
    s.add(row)
    if not trusted:
        row.status = "IGNORED_UNTRUSTED"
        row.handling = f"IGNORED_UNTRUSTED: {why}. No action taken."
        s.flush()
        return Outcome("IGNORED_UNTRUSTED", handling=row.handling)
    parsed = parse_fn(msg.subject, msg.body)
    ver, cur = settings_store.current(s)
    if not parsed.is_rule_change and not parsed.changes and not parsed.unsafe_requests:
        row.status = "NOT_A_RULE_CHANGE"
        row.handling = "Trusted sender, but no rule change found; nothing done."
        s.flush()
        return Outcome("NOT_A_RULE_CHANGE", handling=row.handling)
    applied, rejected = evaluate(parsed, cur)
    new_ver = None
    if applied:
        new_ver = settings_store.apply(s, applied, source=f"email from {msg.sender}", note=msg.subject[:200])
    status = "APPLIED" if applied and not rejected else "PARTIAL" if applied else "REJECTED"
    row.status = status
    row.settings_version = new_ver
    row.handling = (f"{status}: applied {applied}; " if applied else f"{status}: ") + \
        ("; ".join(f"{a} not applied ({b})" for a, b in rejected) or "nothing rejected")
    s.flush()
    return Outcome(status, applied, rejected, row.handling, new_ver, build_reply(msg.subject, applied, rejected, new_ver),
                   recheck=bool(applied))
