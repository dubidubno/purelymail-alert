# purelymail-alert

Uses the [Purelymail](https://purelymail.com) API to get all mail accounts, then checks each one via IMAP for unread mail. Optionally sends results by email. Also tracks account credit balance over time.

## Setup

```bash
git clone https://github.com/dubidubno/purelymail-alert.git
cd purelymail-alert
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

## Configuration

Copy the example files and edit them:

```bash
cp settings.example.yaml settings.yaml
cp .secrets.example.yaml .secrets.yaml
chmod 600 .secrets.yaml
```

**`settings.yaml`** — pricing model, SMTP settings, and other options:

```yaml
pricing_model: advanced  # "advanced" (pay-as-you-go) or "simple" ($10/year flat fee)
smtp_host: "smtp.example.com"
smtp_port: 587
smtp_user: "alerts@example.com"
smtp_from: "alerts@example.com"
smtp_to:   "admin@example.com"
```

Set `pricing_model: simple` if you are on the flat-fee plan. This hides the burn rate and runway estimate, which are meaningless for a fixed annual charge. The credit balance is always shown regardless of plan.

**`.secrets.yaml`** — API token and SMTP password:

```yaml
purelymail_api_token: "pm-live-your-token-here"
smtp_password:        "your-smtp-password-here"
```

Your API token is found in the Purelymail control panel under **Account → API**.

## User credentials file

Create a file called `user_passwords` (one account per line, `user:password` format):

```
alice@yourdomain.com:hunter2
bob@yourdomain.com:correct-horse-battery
```

```bash
chmod 600 user_passwords
```

## Usage

Print report to stdout:

```bash
.venv/bin/python purelymail-alert.py
```

Send report by email instead:

```bash
.venv/bin/python purelymail-alert.py --email
```

Output report as JSON (compact on stdout, pretty-printed when emailed):

```bash
.venv/bin/python purelymail-alert.py --json
.venv/bin/python purelymail-alert.py --json --email
```

To pretty-print standard output you can use `jq`:
```bash
.venv/bin/python purelymail-alert.py --json | jq .
```

## Credit history

Account credit is recorded to `credit_history/<year>.csv` on each run. This is used to estimate burn rate and how long the remaining credit will last.

The burn rate window is set by `credit_history_days` in `settings.yaml`. Use a single number (`90`), `0` for all history, or a list (`[7, 30, 90]`) to show one burn rate per window.

## Logs

Logs are written to the `log/` directory next to the script. One log file per day, kept for 30 days. If something isn't working, check `log/purelymail-alert.log` first.

## Cron example

Run daily at 07:00 and email results:

```
0 7 * * * cd /path/to/purelymail-alert && .venv/bin/python purelymail-alert.py --email
```

## License

This project is licensed under the [GNU General Public License v3.0 or later](LICENSE).
