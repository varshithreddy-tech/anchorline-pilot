"""IMAP reading + sender authentication check."""
from __future__ import annotations
import email
import imaplib
import re
from dataclasses import dataclass
from email.header import decode_header, make_header
from email.utils import parseaddr, parsedate_to_datetime

from core.config import env


@dataclass
class Msg:
    message_id: str
    sender: str
    subject: str
    body: str
    auth_header: str
    received_at: object
    reply_to: str = ""
    kind: str = "system"


def _dec(v) -> str:
    try:
        return str(make_header(decode_header(v or "")))
    except Exception:  # noqa: BLE001
        return v or ""


def auth_passes(auth_results: str, from_domain: str) -> bool:
    """True if the Authentication-Results header shows SPF or DKIM = pass aligned to the sender's domain."""
    if not auth_results:
        return False
    d = from_domain.lower()
    low = auth_results.lower()
    for m in re.finditer(r"dkim=pass[^;]*", low):
        seg = m.group(0)
        hd = re.search(r"header\.(?:d|i)=@?([^\s;]+)", seg)
        if hd and (hd.group(1) == d or hd.group(1).endswith("." + d) or d.endswith("." + hd.group(1))):
            return True
    for m in re.finditer(r"spf=pass[^;]*", low):
        seg = m.group(0)
        mf = re.search(r"smtp\.(?:mailfrom|helo)=([^\s;]+)", seg)
        if mf:
            dom = mf.group(1).split("@")[-1]
            if dom == d or dom.endswith("." + d) or d.endswith("." + dom):
                return True
    return False


def _body(msg) -> str:
    if msg.is_multipart():
        for part in msg.walk():
            if part.get_content_type() == "text/plain" and "attachment" not in str(part.get("Content-Disposition", "")):
                return part.get_payload(decode=True).decode(part.get_content_charset() or "utf-8", "replace")
        for part in msg.walk():
            if part.get_content_type() == "text/html":
                h = part.get_payload(decode=True).decode(part.get_content_charset() or "utf-8", "replace")
                return re.sub(r"<[^>]+>", " ", h)
        return ""
    p = msg.get_payload(decode=True)
    return p.decode(msg.get_content_charset() or "utf-8", "replace") if p else ""


def strip_quoted(body: str) -> str:
    out = []
    for line in body.splitlines():
        if line.startswith(">") or re.match(r"^On .+wrote:$", line.strip()):
            break
        out.append(line)
    return "\n".join(out).strip()


def parse_raw(raw: bytes) -> Msg:
    m = email.message_from_bytes(raw)
    # Gmail stamps its own Authentication-Results; take every one (the receiving server's is first)
    auth = " ; ".join(m.get_all("Authentication-Results") or [])
    try:
        rec = parsedate_to_datetime(m.get("Date"))
    except Exception:  # noqa: BLE001
        rec = None
    return Msg(message_id=(m.get("Message-ID") or "").strip() or f"nomid-{hash(raw)}", sender=parseaddr(m.get("From", ""))[1].lower(),
               subject=_dec(m.get("Subject")), body=strip_quoted(_body(m)), auth_header=auth, received_at=rec,
               reply_to=parseaddr(m.get("Reply-To", ""))[1].lower())


def inbox_address() -> str:
    """The system's own address (the +anchorline alias). Nothing else in the mailbox is ever read."""
    return env("SYSTEM_EMAIL_INBOX_ADDRESS").lower()


def plain_address() -> str:
    return env("SYSTEM_EMAIL").lower()


def _addrs(msg, *headers) -> set[str]:
    from email.utils import getaddresses
    out = set()
    for h in headers:
        out |= {a.lower() for _, a in getaddresses(msg.get_all(h, []) or []) if a}
    return out


def classify(to_addrs: set[str], sender: str, rules_from: str, inbox_addr: str, plain_addr: str) -> str | None:
    """'system' = addressed to the +anchorline address; 'plain_rules' = plain address but from RULES_FROM; None = ignore completely."""
    if inbox_addr and inbox_addr in to_addrs:
        return "system"
    if plain_addr and plain_addr in to_addrs and sender == rules_from:
        return "plain_rules"
    return None


SIGNATURE = "- Anchorline pilot system (paper trading)"


def is_own_mail(parsed, body: str) -> bool:
    """The system never reads its own acknowledgements/reports (guards against reply loops)."""
    return bool(parsed.get("X-Anchorline-System")) or SIGNATURE in (body or "") or "Anchorline pilot" in (parsed.get("Subject") or "") and "report" in (parsed.get("Subject") or "").lower()


def _folders(imap) -> list[str]:
    """INBOX plus Gmail's All Mail and Spam (found by their special-use flags, any language)."""
    out = ["INBOX"]
    typ, data = imap.list()
    for raw in data or []:
        line = raw.decode("utf-8", "replace") if isinstance(raw, bytes) else str(raw)
        m = re.match(r'\((?P<flags>[^)]*)\) "(?P<sep>[^"]*)" (?P<name>.+)$', line)
        if not m:
            continue
        flags, name = m.group("flags"), m.group("name").strip().strip('"')
        if "\\All" in flags or "\\Junk" in flags:
            out.append(name)
    return out


def fetch_unread(limit: int = 30, days: int = 7) -> list[Msg]:
    """Read-only. Searches INBOX, All Mail and Spam for mail TO the +anchorline address (and, from RULES_FROM only, to the plain
    address). Folders are opened read-only and messages fetched with BODY.PEEK, so no flag is ever changed and nothing is moved or
    deleted. Processed messages are tracked by Message-ID in the database, not by IMAP flags."""
    from datetime import datetime, timedelta, timezone
    from core import config
    inbox_addr, plain_addr, rules_from = inbox_address(), plain_address(), config.rules_from()
    if not inbox_addr:
        return []
    since = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%d-%b-%Y")
    queries = [f'(SINCE {since} TO "{inbox_addr}")']
    if plain_addr and rules_from:
        queries.append(f'(SINCE {since} FROM "{rules_from}" TO "{plain_addr}")')
    imap = imaplib.IMAP4_SSL("imap.gmail.com", 993, timeout=25)
    seen_ids, out = set(), []
    try:
        imap.login(env("SYSTEM_EMAIL"), env("SYSTEM_EMAIL_APP_PASSWORD"))
        for folder in _folders(imap):
            try:
                typ, _ = imap.select(f'"{folder}"', readonly=True)
            except Exception:  # noqa: BLE001
                continue
            if typ != "OK":
                continue
            for q in queries:
                typ, data = imap.search(None, q)
                for i in (data[0].split() if typ == "OK" and data and data[0] else [])[-limit:]:
                    typ, d = imap.fetch(i, "(BODY.PEEK[])")
                    if typ != "OK" or not d or not isinstance(d[0], tuple):
                        continue
                    raw = d[0][1]
                    parsed = email.message_from_bytes(raw)
                    to = _addrs(parsed, "To", "Cc", "Delivered-To", "X-Original-To")
                    msg = parse_raw(raw)
                    if is_own_mail(parsed, msg.body):
                        continue
                    kind = classify(to, msg.sender, rules_from, inbox_addr, plain_addr)
                    if kind is None or msg.message_id in seen_ids:
                        continue
                    seen_ids.add(msg.message_id)
                    msg.kind = kind
                    out.append(msg)
    finally:
        try:
            imap.logout()
        except Exception:  # noqa: BLE001
            pass
    return out
