#!/usr/bin/env python3
"""
purelymail-alert.py — Purelymail account health check.

Plain text output by default; pass --email to send an HTML email instead.
"""

import argparse
import csv
import html
import imaplib
import json
import logging
import re
import smtplib
import socket
import sys
import urllib.request
from datetime import date, datetime
from email.mime.text import MIMEText
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path

from dynaconf import Dynaconf

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

LOG_DIR = Path(__file__).parent / "log"
LOG_DIR.mkdir(exist_ok=True)

log = logging.getLogger("purelymail-alert")
log.setLevel(logging.DEBUG)

_file_handler = TimedRotatingFileHandler(
    LOG_DIR / "purelymail-alert.log",
    when="midnight",
    backupCount=30,
    encoding="utf-8",
)
_file_handler.setLevel(logging.DEBUG)
_file_handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
log.addHandler(_file_handler)


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

_BASE = Path(__file__).parent
settings = Dynaconf(settings_files=[_BASE / "settings.yaml", _BASE / ".secrets.yaml"])

API_BASE = "https://purelymail.com"
IMAP_HOST = "imap.purelymail.com"
IMAP_PORT = 993
CREDS_FILE = Path(__file__).parent / "user_passwords"
CREDIT_HISTORY = Path(__file__).parent / "credit_history.csv"


def fatal(msg: str) -> None:
    print(f"ERROR: {msg}", file=sys.stderr)
    log.error(msg)
    sys.exit(1)


def get_token() -> str:
    token = settings.get("PURELYMAIL_API_TOKEN", "")
    if not token:
        fatal("PURELYMAIL_API_TOKEN not set in .secrets.yaml")
    return token


# ---------------------------------------------------------------------------
# Credentials file
# ---------------------------------------------------------------------------

def load_credentials() -> list[tuple[str, str]]:
    if not CREDS_FILE.exists():
        fatal(f"Credentials file not found: {CREDS_FILE}")
    creds = []
    for raw in CREDS_FILE.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        user, _, password = line.partition(":")
        if not user or not password:
            log.warning("Skipping malformed credentials line: %r", raw)
            continue
        creds.append((user.strip(), password.strip()))
    return creds


# ---------------------------------------------------------------------------
# Purelymail API
# ---------------------------------------------------------------------------

def check_account_credit(token: str) -> str | None:
    req = urllib.request.Request(
        f"{API_BASE}/api/v0/checkAccountCredit",
        data=b"{}",
        headers={
            "Purelymail-Api-Token": token,
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            body = json.loads(resp.read())
            return body["result"]["credit"]
    except Exception as exc:
        log.error("Failed to call checkAccountCredit API: %s", exc)
        return None


def append_credit_history(credit: str) -> None:
    new_file = not CREDIT_HISTORY.exists() or CREDIT_HISTORY.stat().st_size == 0
    with CREDIT_HISTORY.open("a", newline="") as f:
        writer = csv.writer(f)
        if new_file:
            writer.writerow(["datetime", "credit"])
        try:
            credit_val = f"{float(credit):.2f}"
        except (TypeError, ValueError):
            log.error("Unexpected credit value from API: %r", credit)
            credit_val = str(credit)
        writer.writerow([
            datetime.now().astimezone().isoformat(timespec="seconds"),
            credit_val,
        ])


def list_api_users(token: str) -> list[str]:
    req = urllib.request.Request(
        f"{API_BASE}/api/v0/listUser",
        data=b"{}",
        headers={
            "Purelymail-Api-Token": token,
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            body = json.loads(resp.read())
            users = body["result"]["users"]
            log.info("API returned %d users", len(users))
            return users
    except Exception as exc:
        log.error("Failed to call listUser API: %s", exc)
        sys.exit(1)


# ---------------------------------------------------------------------------
# IMAP
# ---------------------------------------------------------------------------

def check_imap(user: str, password: str) -> tuple[bool, int | None]:
    """
    Returns (login_ok, unseen_count).
    unseen_count is None on error after successful login.
    """
    imap = None
    try:
        imap = imaplib.IMAP4_SSL(IMAP_HOST, IMAP_PORT)
        imap.socket().settimeout(10)
    except Exception as exc:
        log.error("IMAP connection error for %s: %s", user, exc)
        return False, None

    try:
        imap.login(user, password)
    except imaplib.IMAP4.error as exc:
        log.warning("IMAP login failed for %s: %s", user, exc)
        return False, None
    except Exception as exc:
        log.error("Unexpected IMAP error for %s: %s", user, exc)
        return False, None

    try:
        status, data = imap.status("INBOX", "(UNSEEN)")
        if status != "OK":
            log.error("IMAP STATUS failed for %s: %s", user, data)
            return True, None
        raw = data[0].decode() if isinstance(data[0], bytes) else (data[0] or "")
        match = re.search(r"\(UNSEEN (\d+)\)", raw)
        unseen = int(match.group(1)) if match else 0
        log.info("%s INBOX UNSEEN=%d", user, unseen)
        return True, unseen
    except Exception as exc:
        log.error("IMAP STATUS error for %s: %s", user, exc)
        return True, None
    finally:
        try:
            imap.logout()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Output helpers
# ---------------------------------------------------------------------------

def build_report(entries: list[tuple[str, str]], clean: int, credit: str | None) -> str:
    lines = []
    if entries:
        width = max(len(user) for user, _ in entries)
        for user, msg in entries:
            lines.append(f"{user:<{width}}  {msg}")
    if clean:
        lines.append("")
        lines.append(f"{clean} account{'s' if clean != 1 else ''} with no new mail")
    if not lines:
        lines.append("All clear.")
    lines.append("")
    if credit is not None:
        try:
            lines.append(f"Account credit: {float(credit):.2f}")
        except (TypeError, ValueError):
            lines.append(f"Account credit: {credit}")
    lines.append(socket.gethostname())
    lines.append(str(Path(__file__).resolve()))
    lines.append(datetime.now().astimezone().isoformat(timespec="seconds"))
    return "\n".join(lines)


def send_email(subject: str, plain_body: str) -> None:
    host = settings.get("SMTP_HOST", "")
    port = int(settings.get("SMTP_PORT", 587))
    smtp_user = settings.get("SMTP_USER", "")
    smtp_password = settings.get("SMTP_PASSWORD", "")
    from_addr = settings.get("SMTP_FROM", smtp_user)
    to_addr = settings.get("SMTP_TO", "")

    if not all([host, smtp_user, smtp_password, to_addr]):
        log.error("Incomplete SMTP config in .env; cannot send email")
        sys.exit(1)

    html_body = f"<pre>{html.escape(plain_body)}</pre>"
    msg = MIMEText(html_body, "html", "utf-8")
    msg["Subject"] = subject
    msg["From"] = from_addr
    msg["To"] = to_addr

    try:
        if port == 465:
            with smtplib.SMTP_SSL(host, port, timeout=15) as smtp:
                smtp.login(smtp_user, smtp_password)
                smtp.send_message(msg)
        else:
            with smtplib.SMTP(host, port, timeout=15) as smtp:
                smtp.ehlo()
                smtp.starttls()
                smtp.login(smtp_user, smtp_password)
                smtp.send_message(msg)
        log.info("Email sent to %s", to_addr)
    except Exception as exc:
        log.error("Failed to send email: %s", exc)
        sys.exit(1)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main() -> None:
    parser = argparse.ArgumentParser(description="Purelymail account health check")
    parser.add_argument("--email", action="store_true", help="Send results via email")
    args = parser.parse_args()

    token = get_token()
    creds = load_credentials()
    cred_users = {user for user, _ in creds}

    api_users = list_api_users(token)
    credit = check_account_credit(token)
    if credit is not None:
        append_credit_history(credit)

    entries: list[tuple[str, str]] = []
    clean = 0

    # Cross-reference: API users with no credentials entry
    for api_user in sorted(api_users):
        if api_user not in cred_users:
            log.warning("No credentials for API user: %s", api_user)
            entries.append((api_user, "missing from password file"))

    # IMAP check for each credential
    for user, password in creds:
        login_ok, unseen = check_imap(user, password)
        if not login_ok:
            entries.append((user, "login error"))
        elif unseen is not None and unseen > 0:
            entries.append((user, f"{unseen} unread"))
        elif unseen == 0:
            clean += 1

    report = build_report(entries, clean, credit)

    if args.email:
        today = date.today().isoformat()
        if entries:
            subject = f"Purelymail alert — {today}"
        else:
            subject = f"Purelymail — All clear ({today})"
        send_email(subject, report)
    else:
        print(report)


if __name__ == "__main__":
    main()
