# EC2 maintenance policy — VAYREN live host (PREPARED, NOT APPLIED)

Status: **prepared as repo artifacts only**. No EC2 timer, needrestart setting,
service unit, code file, credential, position, order, or arming state was changed
while producing this document. Applying any of it requires explicit operator
authorization and a fresh backup.

## Evidence this policy is based on (read-only probes)

| Probe (UTC) | Finding |
|---|---|
| 2026-11-28 16:29–16:32 | FYERS `PROFILE ok`, `POSITIONS=0`, `ORDERS_ALL=0` (browser UA required; stdlib UA gets `403 code 1010` even with a valid token, JWT `exp 2026-11-29T00:30Z`). |
| 2026-11-28 16:29–16:32 | Gateway: broker CONNECTED (`XV29244`), `POSITIONS=0`, `ORDERS=0`, stops `NONE — no open positions`, reconciliation `SYNCED`, strategy `BLOCKED` (`live confirmation required`), execution not ready. |
| 2026-11-28 16:29–16:32 | `live_session.json`: `desired_state.status=STOPPED`, `armed=false`, mode LIVE, stopped 2026-11-27T15:55:12Z, recovery `NOT_REQUIRED`. No FILL / ORDER / POSITION_UPDATED after the 26-Nov 05:45 IFCI fill; all 22 journals end 2026-11-27T15:55Z. |
| 2026-11-28 20:56:13 | `vayren-remote`: `ActiveState=active`, `MainPID=1251991`, `ExecMainStartTimestamp=2026-11-27T02:26:17Z`, `NRestarts=0`. EC2 HEAD `0dc009a85867cc241e72526f39bf55282220cdc6` (same as local + GitHub). |
| 2026-11-28 20:56 | `apt-daily-upgrade.timer` last fired 2026-11-28T06:48:16Z (found no packages; service unaffected), next 2026-11-29T06:09:59Z — **inside NSE live window** (03:45–10:00 UTC / 09:15–15:30 IST). `apt-daily.timer` next 2026-11-29T00:31:24Z. |
| 2026-11-28 20:56 | `needrestart` is installed, but `/etc/needrestart/needrestart.conf` has `#$nrconf{restart} = 'i';` (commented → default list mode). No automatic service restart was proven today. Service journal shows only operator-initiated stop/start pairs on 25-Nov. |

## Rules (apply only after authorization)

1. **No package upgrade or service restart during NSE hours** (03:45–10:00 UTC,
   i.e. 09:15–15:30 IST, Mon–Fri). Move `apt-daily-upgrade` to 12:30 UTC with a
   bounded random delay: `deploy/apt-daily-upgrade.timer.d-vayren.conf.example`.
2. **Needrestart must never restart `vayren-remote` or any trading process.**
   Install `deploy/needrestart-vayren.conf.example` as
   `/etc/needrestart/conf.d/99-vayren.conf`, keep restart mode in list/manual
   form, and treat a pending-restart notice as an operator task, never an
   automatic action.
3. **Application code changes are deploy-gated, never maintenance-gated.** An
   unattended-upgrades run must not replace Python/Rust sources or restart the
   service; code rollout is a separate, sha-verified, explicitly authorized step.
4. **Emergency security patch path (out-of-hours only):** operator approval →
   fresh backup + snapshot → verify `POSITIONS=0` / `ORDERS=0` / `armed=false` →
   apply patch outside 03:45–10:00 UTC → read back unit/timer state → verify
   gateway `SYNCED` and `BLOCKED` → record SHA + timestamp. If market is open
   and the patch cannot wait, stop the strategy first with operator consent;
   never patch a running armed session.
5. **No auto-arm proof:** the service file contains no arming command, no order
   placement, and no `start(confirmed=True)` call. Arming lives solely in the
   operator consent ceremony in Python (`confirm_live`); `armed=false` and
   `desired_state.status=STOPPED` were read back after every observation.
   The timer/needrestart settings cannot arm anything — they can only start or
   restart the transport process, which comes up DISARMED and BLOCKED.

## Exact commands — PREP ONLY, DO NOT RUN WITHOUT EXPLICIT AUTHORIZATION

```bash
# 1. Fresh backup + snapshot (authorization required for mutation)
sudo tar czf /home/ubuntu/vayren-backup-maintenance-$(date -u +%Y%m%dT%H%M%SZ).tar.gz \
  /home/ubuntu/vayren-core /home/ubuntu/.vayren

# 2. Needrestart blacklist (authorization required)
sudo install -m 0644 \
  /home/ubuntu/vayren-core/deploy/needrestart-vayren.conf.example \
  /etc/needrestart/conf.d/99-vayren.conf
sudo needrestart -v            # must report no restart for vayren-remote

# 3. Move apt upgrade outside NSE hours (authorization required)
sudo mkdir -p /etc/systemd/system/apt-daily-upgrade.timer.d
sudo install -m 0644 \
  /home/ubuntu/vayren-core/deploy/apt-daily-upgrade.timer.d-vayren.conf.example \
  /etc/systemd/system/apt-daily-upgrade.timer.d/99-vayren.conf
sudo systemctl daemon-reload
systemctl list-timers apt-daily-upgrade.timer --no-pager   # expect ~12:30 UTC

# 4. Read-backs after ANY maintenance (no arming, no order)
systemctl show vayren-remote -p ActiveState -p MainPID -p NRestarts
cat /home/ubuntu/.vayren/data/live/live_session.json | grep -E '"armed"|"status"'
# gateway snapshot must still read: SYNCED / BLOCKED / POSITIONS=0 / ORDERS=0
```

## Rollback

```bash
sudo rm -f /etc/needrestart/conf.d/99-vayren.conf \
           /etc/systemd/system/apt-daily-upgrade.timer.d/99-vayren.conf
sudo systemctl daemon-reload
```

No rollback of application code is involved: this policy changes only OS
maintenance scheduling. It is byte-for-byte independent of the SL, market-data,
universe, sizing, order-identity, and strategy fixes prepared in the repo.
