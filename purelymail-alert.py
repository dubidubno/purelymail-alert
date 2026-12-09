#!/usr/bin/env python3
# purelymail-alert — Purelymail account health check.
# Copyright (C) 2026 Jarle
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.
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
from datetime import date, datetime, timedelta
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
TOPUP_THRESHOLD = 5.00  # minimum top-up is $10; any day-over-day increase above this is a top-up
IMAP_HOST = "imap.purelymail.com"
IMAP_PORT = 993
CREDS_FILE = Path(__file__).parent / "user_passwords"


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
    seen: dict[str, str] = {}
    for raw in CREDS_FILE.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        user, _, password = line.partition(":")
        if not user or not password:
            log.warning("Skipping malformed credentials line: %r", raw)
            continue
        user = user.strip()
        if user in seen:
            log.warning("Duplicate entry for %s in credentials file; using last", user)
        seen[user] = password.strip()
    return list(seen.items())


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
    now = datetime.now().astimezone()
    path = Path(__file__).parent / "credit_history" / f"{now.year}.csv"
    path.parent.mkdir(exist_ok=True)
    new_file = not path.exists() or path.stat().st_size == 0
    with path.open("a", newline="") as f:
        writer = csv.writer(f)
        if new_file:
            writer.writerow(["datetime", "credit"])
        try:
            credit_val = f"{float(credit):.2f}"
        except (TypeError, ValueError):
            log.error("Unexpected credit value from API: %r", credit)
            credit_val = str(credit)
        writer.writerow([now.isoformat(timespec="seconds"), credit_val])


def load_credit_history(since: date | None = None) -> list[tuple[date, float]]:
    hist_dir = Path(__file__).parent / "credit_history"
    rows: list[tuple[datetime, float]] = []
    for csv_path in sorted(hist_dir.glob("*.csv")):
        try:
            with csv_path.open(newline="") as fh:
                for row in csv.DictReader(fh):
                    try:
                        rows.append((datetime.fromisoformat(row["datetime"]), float(row["credit"])))
                    except (KeyError, ValueError, TypeError):
                        continue
        except OSError:
            log.warning("Could not read credit history file: %s", csv_path)
    by_date: dict[date, tuple[datetime, float]] = {}
    for dt, credit in rows:
        day = dt.date()
        if since and day < since:
            continue
        if day not in by_date or dt > by_date[day][0]:
            by_date[day] = (dt, credit)
    return sorted([(day, credit) for day, (_, credit) in by_date.items()], key=lambda t: t[0])


def estimate_runway(history: list[tuple[date, float]], window_days: int) -> dict | None:
    if len(history) < 2:
        return None
    epoch = history[0][0]
    xs = [(d - epoch).days for d, _ in history]
    # Credit only goes down through usage, so any increase is a top-up. Remove
    # each top-up by shifting all earlier values up by its size, which leaves
    # a continuous burn-only series that spans the whole window.
    ys = [c for _, c in history]
    for i in range(1, len(ys)):
        jump = ys[i] - ys[i - 1]
        if jump > TOPUP_THRESHOLD:
            for j in range(i):
                ys[j] += jump
    n = len(xs)
    mean_x = sum(xs) / n
    mean_y = sum(ys) / n
    ss_xy = sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys))
    ss_xx = sum((x - mean_x) ** 2 for x in xs)
    if ss_xx == 0 or ss_xy / ss_xx >= 0:
        return None
    burn_rate = abs(ss_xy / ss_xx)
    last_day, last_credit = history[-1]
    days_remaining = last_credit / burn_rate
    if days_remaining > 36500:
        return None
    est_date = last_day + timedelta(days=round(days_remaining))
    return {
        "burn_rate_per_day": round(burn_rate, 4),
        "days_remaining": round(days_remaining),
        "estimated_depletion": est_date.isoformat(),
        "window_days": window_days,
    }


def get_windows() -> list[int]:
    """Burn-rate windows in days from CREDIT_HISTORY_DAYS (int or list); 0 = all history."""
    raw = settings.get("CREDIT_HISTORY_DAYS", 90)
    values = raw if isinstance(raw, (list, tuple)) else [raw]
    windows: list[int] = []
    for v in values:
        n = int(v)
        if n not in windows:
            windows.append(n)
    return windows or [90]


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
        fatal(f"Failed to call listUser API: {exc}")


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
        imap = imaplib.IMAP4_SSL(IMAP_HOST, IMAP_PORT, timeout=10)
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

_STATUS_LABELS = {
    "missing_password": "missing from password file",
    "not_in_api": "not found in API",
    "login_error": "login error",
}

_SUMMARY_LABELS = [
    ("unread",           "account{s} with unread mail"),
    ("clean",            "account{s} with no new mail"),
    ("missing_password", "account{s} missing from password file"),
    ("not_in_api",       "account{s} not found in API"),
    ("login_error",      "account{s} with login error"),
]


def build_report(entries: list[tuple[str, str, int | None]], clean: int, credit: str | None, runways: list[dict] | None = None, elapsed: float | None = None) -> str:
    lines = []
    if entries:
        width = max(len(user) for user, _, _ in entries)
        unread_counts = [c for _, status, c in entries if status == "unread" and c is not None]
        num_width = len(str(max(unread_counts, default=0)))
        for user, status, count in entries:
            if status == "unread" and count is not None:
                lines.append(f"{user:<{width}}  {count:>{num_width}} unread")
            else:
                label = _STATUS_LABELS.get(status, status)
                lines.append(f"{user:<{width}}  {label}")

    counts = {s: sum(1 for _, st, _ in entries if st == s) for s, _ in _SUMMARY_LABELS}
    counts["clean"] = clean
    total = sum(counts.values())

    summary_rows = [
        (n, tmpl.format(s="s" if n != 1 else ""))
        for key, tmpl in _SUMMARY_LABELS
        if (n := counts[key])
    ]
    summary_rows.append((total, f"total account{'s' if total != 1 else ''}"))

    lines.append("")
    w = len(str(max(n for n, _ in summary_rows)))
    for n, label in summary_rows:
        lines.append(f"{n:>{w}} {label}")
    lines.append("")
    if credit is not None:
        try:
            lines.append(f"Account credit: {float(credit):.2f}")
        except (TypeError, ValueError):
            lines.append(f"Account credit: {credit}")
        for runway in runways or []:
            window_label = "all history" if runway["window_days"] == 0 else f"{runway['window_days']}-day window"
            lines.append(
                f"Burn rate: {runway['burn_rate_per_day']:.4f}/day ({window_label})"
                f" — ~{runway['days_remaining']} days remaining"
                f" (est. {runway['estimated_depletion']})"
            )
        lines.append("")
    lines.append(socket.gethostname())
    lines.append(str(Path(__file__).resolve()))
    lines.append(datetime.now().astimezone().isoformat(timespec="seconds"))
    if elapsed is not None:
        lines.append(f"Done in {elapsed:.1f}s")
    return "\n".join(lines)


def build_json_report(
    entries: list[tuple[str, str, int | None]],
    clean: int,
    credit: str | None,
    runways: list[dict] | None = None,
    elapsed: float | None = None,
) -> dict:
    alerts = []
    for user, status, count in entries:
        entry: dict = {"user": user, "status": status}
        if count is not None:
            entry["unseen"] = count
        alerts.append(entry)

    unread = sum(1 for _, s, _ in entries if s == "unread")
    login_errors = sum(1 for _, s, _ in entries if s == "login_error")
    missing_password = sum(1 for _, s, _ in entries if s == "missing_password")
    not_in_api = sum(1 for _, s, _ in entries if s == "not_in_api")

    if login_errors:
        overall = "error"
    elif missing_password or not_in_api:
        overall = "warning"
    else:
        overall = "ok"

    total = clean + len(entries)
    data: dict = {
        "status": overall,
        "timestamp": datetime.now().astimezone().isoformat(timespec="seconds"),
        "host": socket.gethostname(),
        "alerts": alerts,
        "summary": {
            "total": total,
            "ok": clean,
            "unread": unread,
            "login_error": login_errors,
            "missing_password": missing_password,
            "not_in_api": not_in_api,
        },
    }
    if credit is not None:
        try:
            data["credit"] = round(float(credit), 2)
        except (TypeError, ValueError):
            data["credit"] = credit
    if runways:
        data["runways"] = runways
    if elapsed is not None:
        data["elapsed_seconds"] = round(elapsed, 1)
    return data


def send_email(subject: str, plain_body: str) -> None:
    host = settings.get("SMTP_HOST", "")
    port = int(settings.get("SMTP_PORT", 587))
    smtp_user = settings.get("SMTP_USER", "")
    smtp_password = settings.get("SMTP_PASSWORD", "")
    from_addr = settings.get("SMTP_FROM", smtp_user)
    to_addr = settings.get("SMTP_TO", "")

    if not all([host, to_addr]):
        log.error("Incomplete SMTP config; cannot send email")
        sys.exit(1)

    html_body = f"<!DOCTYPE html><html><head><meta charset='utf-8'></head><body><pre>{html.escape(plain_body)}</pre></body></html>"
    msg = MIMEText(html_body, "html", "utf-8")
    msg["Subject"] = subject
    msg["From"] = from_addr
    msg["To"] = to_addr

    try:
        if port == 465:
            with smtplib.SMTP_SSL(host, port, timeout=15) as smtp:
                if smtp_user and smtp_password:
                    smtp.login(smtp_user, smtp_password)
                smtp.send_message(msg)
        else:
            with smtplib.SMTP(host, port, timeout=15) as smtp:
                smtp.ehlo()
                if smtp_user and smtp_password:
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
    parser.add_argument("--json", action="store_true", help="Output report as JSON")
    args = parser.parse_args()

    start = datetime.now()
    log.info("*************** Starting purelymail-alert")

    token = get_token()
    creds = load_credentials()
    cred_users = {user for user, _ in creds}

    api_users = list_api_users(token)
    credit = check_account_credit(token)
    if credit is not None:
        append_credit_history(credit)

    pricing_model = settings.get("PRICING_MODEL", "advanced").lower()

    runways: list[dict] = []
    if pricing_model == "advanced":
        windows = get_windows()
        today = date.today()
        cutoff = None if 0 in windows else today - timedelta(days=max(windows))
        history = load_credit_history(since=cutoff)
        for w in windows:
            w_history = [h for h in history if h[0] >= today - timedelta(days=w)] if w > 0 else history
            runway = estimate_runway(w_history, w)
            if runway is not None:
                runways.append(runway)

    entries: list[tuple[str, str, int | None]] = []
    clean = 0

    api_user_set = set(api_users)

    # Cross-reference: API users with no credentials entry
    for api_user in sorted(api_users):
        if api_user not in cred_users:
            log.warning("No credentials for API user: %s", api_user)
            entries.append((api_user, "missing_password", None))

    # Cross-reference: credentials with no matching API user
    for user, _ in creds:
        if user not in api_user_set:
            log.warning("Credentials user not found in API: %s", user)
            entries.append((user, "not_in_api", None))

    # IMAP check for each credential
    for user, password in creds:
        login_ok, unseen = check_imap(user, password)
        if not login_ok:
            entries.append((user, "login_error", None))
        elif unseen is not None and unseen > 0:
            entries.append((user, "unread", unseen))
        elif unseen == 0:
            clean += 1

    elapsed = (datetime.now() - start).total_seconds()

    if args.json:
        data = build_json_report(entries, clean, credit, runways=runways, elapsed=elapsed)
        body = json.dumps(data, indent=2) if args.email else json.dumps(data)
    else:
        body = build_report(entries, clean, credit, runways=runways, elapsed=elapsed)

    if args.email:
        today = date.today().isoformat()
        subject = f"Purelymail alert — {today}" if entries else f"Purelymail — All clear ({today})"
        send_email(subject, body)
    else:
        print(body)

    log.info("Done in %.1fs", (datetime.now() - start).total_seconds())


if __name__ == "__main__":
    main()
