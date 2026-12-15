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


def fetch_unread(limit: int = 20) -> list[Msg]:
    """Unread messages, fetched with BODY.PEEK so we only mark them seen after handling."""
    imap = imaplib.IMAP4_SSL("imap.gmail.com", 993, timeout=20)
    out = []
    try:
        imap.login(env("SYSTEM_EMAIL"), env("SYSTEM_EMAIL_APP_PASSWORD"))
        imap.select("INBOX")
        typ, data = imap.search(None, "UNSEEN")
        ids = data[0].split()[-limit:]
        for i in ids:
            typ, d = imap.fetch(i, "(BODY.PEEK[])")
            if typ == "OK" and d and isinstance(d[0], tuple):
                msg = parse_raw(d[0][1])
                msg.uid = i.decode() if hasattr(msg, "uid") or True else ""
                out.append(msg)
    finally:
        try:
            imap.logout()
        except Exception:  # noqa: BLE001
            pass
    return out


def mark_seen(message_ids: list[str]):
    if not message_ids:
        return
    imap = imaplib.IMAP4_SSL("imap.gmail.com", 993, timeout=20)
    try:
        imap.login(env("SYSTEM_EMAIL"), env("SYSTEM_EMAIL_APP_PASSWORD"))
        imap.select("INBOX")
        for mid in message_ids:
            typ, data = imap.search(None, "HEADER", "Message-ID", mid)
            for i in (data[0].split() if data and data[0] else []):
                imap.store(i, "+FLAGS", "\\Seen")
    finally:
        try:
            imap.logout()
        except Exception:  # noqa: BLE001
            pass
