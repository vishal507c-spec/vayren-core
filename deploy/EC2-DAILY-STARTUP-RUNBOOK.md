# EC2 daily startup — operator runbook

Scheduled 08:45–09:15 **Asia/Kolkata** startup for unattended LIVE trading.
The timer never talks to the broker itself: each fire publishes one request
file under `<data-dir>/live/` and the running `vayren-remote` gateway
(executing the request inside the process that owns `BrokerManager` and
`LiveTradingService`) writes the result. Laptop/desktop availability is not
required for any phase once the auto-start preference below is enabled.

## Schedule (every day; the worker calendar-gates)

| IST | Phase | What happens |
|---|---|---|
| 08:45 | health | host checks (clock sync, disk, gateway unit), calendar verdict |
| 08:50 | auth | FYERS token proved via official `/profile`; valid token reused, expired token renewed through the existing PIN/TOTP auto-auth |
| 08:55 | precheck | account pin, capital, positions/orders counts, reconciliation, candle/strategy readiness (reuses `LiveTradingService.validate()`) |
| 09:00 | start | LIVE start **only if** the auto-start preference is enabled, no manual STOP/DISARM is in force, and every gate passes; pre-open starts land in `WAITING_FOR_MARKET` |
| 09:15 | verify | engine + market/order feed verified after open; one bounded late-start retry if the engine is still down and the session has time left |

FYERS access tokens expire daily at **06:30 IST** (official), so the 08:50
proof/renewal is the daily ceremony. Renewal uses the already-provisioned
auto-auth triple in the EC2 credential store
(`~/.vayren/data/credentials/vayren.fyers.json`, 0600, atomic replace).
No credentials, PINs or tokens are ever written to logs or audit files.

## Enabling unattended LIVE start (explicit operator act)

Scheduled start is **disabled by default**. Enable the standing
authorization once, deliberately, from EC2 — it pins the then-confirmed
FYERS account (stored as a sha256 fingerprint only):

```bash
cd /home/ubuntu/vayren-core
.venv/bin/python -m app.lifecycle.daily_startup \
  --data-dir /home/ubuntu/.vayren/data --strategy-dir /home/ubuntu/.vayren/strategies \
  --set-auto-start
# Disable again at any time (same command with --clear-auto-start), or from
# the desktop via the set_daily_auto_start remote action.
```

Revocation semantics (fail-closed): a manual **STOP**, **DISARM**, setup or
mode edit, or broker switch clears the preference immediately
(`daily_auto_start.json` keeps `cleared_reason` + timestamp). A manual STOP
is therefore never overridden the next morning; re-enable explicitly after
resuming manually.

## Manual authentication day (2FA/CAPTCHA demanded by FYERS)

Auto-auth never bypasses 2FA, CAPTCHA or broker challenges. If FYERS demands
a human step, the 08:50 phase ends in `AUTH_REQUIRED`, automatic retries stop
for the day, and a durable alert (plus Telegram, when configured) carries the
official FYERS login link. Complete the login through the existing
SYSTEM → BROKERS flow, then re-run one phase manually:

```bash
.venv/bin/python -m app.lifecycle.daily_startup --data-dir /home/ubuntu/.vayren/data \
  --strategy-dir /home/ubuntu/.vayren/strategies --phase auth --force
```

## Install / verify

```bash
sudo cp deploy/vayren-daily-startup.service.example /etc/systemd/system/vayren-daily-startup.service
sudo cp deploy/vayren-daily-startup.timer.example    /etc/systemd/system/vayren-daily-startup.timer
sudo systemd-analyze verify /etc/systemd/system/vayren-daily-startup.service
sudo systemd-analyze calendar '*-*-* 08:45:00 Asia/Kolkata'
sudo systemctl daemon-reload
sudo systemctl enable --now vayren-daily-startup.timer
systemctl list-timers vayren-daily-startup.timer --no-pager
# Dry check (no request, no broker call):
.venv/bin/python -m app.lifecycle.daily_startup --data-dir /home/ubuntu/.vayren/data --calendar-only
```

State and evidence (all under `<data-dir>/live/`):

- `daily_startup_state.json` — today's state machine snapshot + next fire
- `daily_startup_audit.jsonl` — one JSON line per event (IST timestamp,
  session date, attempt id, auth status, readiness, engine status, reason,
  recovery action, next scheduled); rotates at 2 MiB × 3
- `daily_startup_alerts.json` — durable deduped alerts (also sent to
  Telegram when `VAYREN_TELEGRAM_BOT_TOKEN`/`VAYREN_TELEGRAM_CHAT_ID` or the
  `vayren:telegram` secure-store entry exists; otherwise journal-only)
- `daily_auto_start.json` — the standing authorization + account fingerprint

## Recovery behaviour

- **EC2 reboot:** units are `Persistent=true`; on boot the gateway restarts
  (existing unit) and the next morning fire resumes the phase for the IST
  clock. A `RUNNING` session found in recovery is resumed only through the
  normal start path (fresh reconciliation inside the engine), never by
  replaying signals.
- **Gateway down at fire time:** the worker times out bounded, records
  `GATEWAY_TIMEOUT` and alerts; nothing is queued for blind replay.
- **429 / broker outage / network failure:** authentication retries are
  bounded (manager cooldown + at most 3 attempts/day, then
  `BLOCKED_RETRY_LIMIT`); phases never tight-loop.
- **Token expiry during market hours:** the gateway poll tick raises one
  urgent `AUTH_EXPIRED_RUNTIME` alert per episode; the engine keeps tracking
  working protective orders and readiness blocks new entries until the
  existing CONNECT flow renews the token.
- **Duplicate fires:** PID lock + per-session phase dedupe
  (`DUPLICATE_IGNORED`) + engine idempotent start — exactly one start.

## Verified special sessions

A source-verified special session (e.g. Muhurat) is a trading day. If its
window opens in the afternoon, the morning phases record
`SPECIAL_SESSION_LATER` and do **not** start LIVE in the morning; start it
manually (or accept the blocked/verify alerts). An unverified special
session fails closed (`BLOCKED_CALENDAR_UNVERIFIED`). The hardcoded holiday
table ends 2026 — extend `data.settings.NSE_HOLIDAYS` before 2027 (the
health phase alerts `CALENDAR_STALE` once the table is out of range).

## Rollback

```bash
sudo systemctl disable --now vayren-daily-startup.timer
sudo rm /etc/systemd/system/vayren-daily-startup.{service,timer}
sudo systemctl daemon-reload
.venv/bin/python -m app.lifecycle.daily_startup --data-dir /home/ubuntu/.vayren/data --clear-auto-start
```

Rollback removes scheduling only; the gateway, engine, strategy, risk and
broker adapters are untouched, and the current LIVE safety state (including
a manual STOP) is preserved exactly.
