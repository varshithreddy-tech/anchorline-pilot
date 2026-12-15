import smtplib
import time
from email.message import EmailMessage

from core.config import env


def send(to: str, subject: str, body: str, in_reply_to: str = "") -> None:
    msg = EmailMessage()
    msg["From"] = env("SYSTEM_EMAIL")
    msg["To"] = to
    if env("SYSTEM_EMAIL_INBOX_ADDRESS"):
        msg["Reply-To"] = env("SYSTEM_EMAIL_INBOX_ADDRESS")  # replies come back to the +anchorline address
    msg["Subject"] = subject
    msg["X-Anchorline-System"] = "1"          # lets the inbox reader skip the system's own mail
    msg["Auto-Submitted"] = "auto-generated"
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
        msg["References"] = in_reply_to
    msg.set_content(body)
    last = None
    for i in range(3):
        try:
            with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=25) as smtp:
                smtp.login(env("SYSTEM_EMAIL"), env("SYSTEM_EMAIL_APP_PASSWORD"))
                smtp.send_message(msg)
            return
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(1.0 * (2 ** i))
    raise last
