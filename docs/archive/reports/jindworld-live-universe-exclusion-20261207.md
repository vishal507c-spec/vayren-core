# JINDWORLD-EQ Exclusion from OBR C1C4 LIVE Trading Universe (2026-12-07)

## 1. Decision & Scope
- **Action:** Removed `NSE:JINDWORLD` (`JINDWORLD-EQ`) **only** from the `OBR C1C4` (`obr-c1c4`) LIVE trading universe (`22 -> 21` stocks).
- **Retained untouched:**
  - Remaining 21 `OBR C1C4` stocks, strategy rules, and order behavior.
  - `JINDWORLD` historical SQLite DB (`D:\ZerodhaTradingData\JINDWORLD.db` and EC2 `/home/ubuntu/.vayren/data/JINDWORLD.db`).
  - `MARKET` chart and `All Symbols` visibility for `JINDWORLD`.
  - `candle_collector` 22-stock selection (`AVANTIFEED` .. `JINDWORLD` .. `ZEEL`) locally and on EC2 `candle_buffer`.
  - Historical `ORDER_REJECTED` audit trail in `live_session.json` (`checkpoints["NSE:JINDWORLD"]`, `reconciled_orders`) and `sessions/NSE_JINDWORLD/journal.jsonl`.
- **No confirmation bypass:** No automatic "Proceed" or confirmation bypass was added for FYERS caution prompts.

## 2. Recorded Evidence (Kept Explicitly Separate — NOT Declared the Same Cause)

### Evidence A — Automated API / RMS MIS Basket Rejections (Pre-existing Execution Audit)
Recorded on FYERS account `C-XV29244` during live `OBR C1C4` `INTRADAY` (`MIS`) short-entry attempts:
1. **2026-12-02 11:45:44–11:45:45 IST** (`2026-12-02T06:15:45.256035+00:00`)
   - Client Order ID: `obr-c1c4:1.0:2:1:20261202:NSE:JINDWORLD:o1` (`SELL 1 @ LIMIT 36.71`)
   - Status: `REJECTED`
   - Venue Error: `venue error: RED:RULE:{Allowed Basket}in Basket NSE.MIS.NSE_MIS_BASKET for JINDWORLD-EQ for C-XV29244 [FYERS_RISK_CUG]`
2. **2026-12-07 11:15:10–11:15:12 IST** (`2026-12-07T05:45:12.167900+00:00`)
   - Client Order ID: `obr-c1c4:1.0:3:1:20261207:NSE:JINDWORLD:o1` (`SELL 2 @ LIMIT 35.83`)
   - Status: `REJECTED`
   - Venue Error: `venue error: RED:RULE:{Allowed Basket}in Basket NSE.MIS.NSE_MIS_BASKET for JINDWORLD-EQ for C-XV29244 [FYERS_RISK_CUG]`
- **Classification:** FYERS RMS API `NSE.MIS.NSE_MIS_BASKET` / `Allowed Basket` rejection for `C-XV29244` (`[FYERS_RISK_CUG]`).

### Evidence B — FYERS UI Screenshot Surveillance Caution (Operator Evidence, 2026-12-07)
Observed directly in the FYERS order screen screenshot for `JINDWORLD-EQ`:
- Surveillance caution label: **`LTASM-I`**
- Interactive confirmation prompt: **`"Please confirm to place the order"`**
- **Classification:** Exchange/broker UI surveillance caution (`LTASM-I`) requiring manual operator confirmation.

> **Causal Separation Note:** Evidence A (`NSE_MIS_BASKET` API rejection) and Evidence B (`LTASM-I` caution + `"Please confirm to place the order"` UI prompt) are documented as **two distinct, independent observations/causes**. They are NOT declared to be the same root cause.

## 3. Pre-Change Exposure & Reconciliation Check
Verified before modifying any live universe file:
- EC2 worker status: `STOPPED` (`running=false`, `desired_state.status="STOPPED"`, `armed=false`)
- Live FYERS broker adapter: `positions=[]`, `open_orders=[]`, `funds={'available': 108.56, 'used': 0.0, 'total': 108.56}`
- EC2 checkpoints (`22/22`) and reconciliation: `status="SYNCED"`, `positions=0`, `orders=0`, `blocks_live=false`, `mismatches=[]`, `uncertain_orders=[]`.
