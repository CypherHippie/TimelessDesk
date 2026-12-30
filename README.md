# Timeless Desk

Timeless Desk is a multi-agent trading desk written in Python. It trades two sleeves:

- **Hyperliquid perpetuals** (crypto perps)
- **Polymarket** short-dated crypto Up/Down markets (15-minute, 1-hour and 4-hour)

It ships with a local web dashboard, a Telegram bot called **Chief**, and local reports.
**It starts in PAPER mode (simulated money) by default.** LIVE trading with real money is off until you
turn it on deliberately (see [LIVE mode](#live-mode-and-guardrails)).

> **Not financial advice.** Trading crypto and prediction markets can lose all of your money.
> Read [DISCLAIMER](DISCLAIMER) before using this software.

---

## Resumen en español

Timeless Desk es un sistema de trading multi-agente en Python para perpetuos de Hyperliquid y
mercados cripto de corta duración en Polymarket. Incluye un dashboard web local, un bot de Telegram
(Chief) y reportes locales. **Arranca siempre en modo PAPER (dinero simulado).** El modo LIVE con
dinero real está apagado por defecto y requiere activarlo a mano con varias llaves de seguridad.
No es asesoría financiera: operar puede hacerte perder todo tu dinero. Revisa las leyes de tu país;
Polymarket restringe el acceso desde muchos países, incluidos Estados Unidos, Reino Unido y Singapur.

---

## Architecture

Agents are threads inside `desk.py` (plus `prediction.py` / `prediction_poly.py`). They talk to each
other only through a shared SQLite database (`db.sqlite`, created on first start).

| Agent | Role |
|---|---|
| **HOUND** | Market scanner: finds candidate setups on the watched coins. |
| **VAULT** | Risk gate: applies the hard limits in `risk.py` (size caps, max open positions, loss pauses). |
| **SHADOW** | Shadow/what-if tracking of signals that were not traded, used for research. |
| **ECHO** | Copy/echo signal weighting from observed market behaviour, capped by `ECHO_MAX_WEIGHT`. |
| **BRAIN** | Combines agent votes into a decision (quorum / majority). |
| **FLASH** | Order execution: places and manages entries (simulated in PAPER, real in LIVE). |
| **ALARM** | Position monitor: stop-losses, blind-feed exits, funding flips. |
| **CASHOUT** | Take-profit tiers and exits. |
| **CHIEF** | Telegram bot and scheduled reports (hourly status, morning brief, daily post-mortem). |
| **PREDICT** | Prediction-market sleeve: Polymarket 15m/1h/4h crypto markets (and legacy HIP-4 logic). |

Supporting modules:

- `supervisor.py` keeps `desk.py` and `dashboard.py` running and restarts them after a crash.
- `live_exec.py` / `poly_live_exec.py`: guarded LIVE order engines for Hyperliquid and Polymarket.
- `killswitch.py`: emergency stop that cancels orders and closes positions.
- `drift_guard.py` / `poly_drift_guard.py`: reduce position size after poor recent results, separately per mode.
- `intel.py`, `fundamentals.py`, `macro_calendar.py`: market intel, news and macro-event blackouts.
- `backtest_gate.py`, `nightly_research.py`, `scorecard.py`, `quant_telemetry.py`: research and analytics.
- `hip3_shadow.py`: shadow tracking for HIP-3 markets.

### Dashboard
A read-only-by-default web UI served on `http://127.0.0.1:8787` (change the port with
`TIMELESS_DASHBOARD_PORT`). 

<img width="1895" height="823" alt="image" src="https://github.com/user-attachments/assets/ea82b6e1-012a-4d09-b86e-3dc6be10fd5e" />


It shows positions, agents, intel, quant analytics and reports, and has
controls for pause, kill switch, settle and mode switching. It only listens on localhost.

<img width="1915" height="923" alt="image" src="https://github.com/user-attachments/assets/e084a41c-93d3-4cb8-ad56-6e8f6872ae88" />


To view it on
a remote server, use an SSH tunnel: `ssh -L 8787:127.0.0.1:8787 user@your-server`.

### Telegram Chief
Optional. Create your own bot with [@BotFather](https://t.me/BotFather), put its token in
`TELEGRAM_BOT_TOKEN` and your chat id in `TELEGRAM_CHAT_ID`. If they are empty, Telegram is simply disabled.

<img width="982" height="891" alt="image" src="https://github.com/user-attachments/assets/92b7ec2d-67d0-4f9e-9f7d-b6b9219ac3f0" />


### Local reports
Chief writes hourly LIVE and PAPER reports, a morning research brief and daily post-mortems into the
database; the dashboard shows them in the Reports tab.


<img width="1240" height="812" alt="image" src="https://github.com/user-attachments/assets/cad47f81-122f-4aa0-9f4b-e5ef27c0af03" />



## Quick start (PAPER)

Requires Python 3.11+ .

```bash
git clone <your-fork-url> timeless-desk
cd timeless-desk
python3 -m venv venv
venv/bin/pip install -r requirements.txt      # Windows: venv\Scripts\pip install -r requirements.txt
cp .env.example .env                          # optional for PAPER; edit later for Telegram/LIVE
./scripts/start.sh                            # Linux/macOS
```

On Windows you can double-click `start_timeless_desk.bat` (stop with `stop_timeless_desk.bat`).
Stop on Linux/macOS with `./scripts/stop.sh`.

Then open <http://127.0.0.1:8787>. No keys are needed for PAPER mode.

For an always-on Linux server, see [CLOUD_DEPLOY.md](CLOUD_DEPLOY.md) and
`systemd/timeless-desk.service`.

## LIVE mode and guardrails

LIVE is **off by default**. Real orders are only possible when every lock below is released:

**Hyperliquid perps**
1. `MODE=LIVE` and `LIVE_MAX_USD` > 0 in `.env` (defaults: `PAPER`, `0`).
2. `HYPERLIQUID_MAIN_WALLET`, `HYPERLIQUID_API_WALLET` and `HYPERLIQUID_API_SECRET` set in `.env`.
   Use a trade-only API wallet; never use your main wallet's private key.
3. Switching to LIVE in the dashboard requires a typed confirmation phrase.

**Polymarket**
1. `prediction_poly.PAPER_ONLY = True` by default. You must edit it to `False`.
2. `POLYMARKET_LIVE_ENABLED=1` in `.env` (default `0`).
3. `POLYMARKET_LIVE_MAX_USD` > 0 (default `0` = off).
4. `POLYMARKET_PRIVATE_KEY` (and funder/signature type if you use a proxy wallet) set in `.env`.
5. The geoblock check must pass.
6. Switching to LIVE in the dashboard requires a typed confirmation phrase.

Other guardrails: the kill switch, daily-loss kill, consecutive-loss pauses, macro-event blackouts,
per-position and per-bet caps, drift guards that shrink size after losses, and a 7-day LIVE pilot
that starts at reduced size. `risk.py` holds the hard limits and checks its own hash at startup.

**Never run two instances against the same wallets.**

## Polymarket geoblock

Polymarket restricts trading from many countries and regions, including the **United States, the
United Kingdom and Singapore**, and others. The desk checks Polymarket's geoblock endpoint before
sending LIVE orders. You are responsible for complying with Polymarket's terms and the laws where you
live and where your server is located. Do not use VPNs or proxies to get around restrictions.

## Configuration reference

Copy `.env.example` to `.env` and fill in what you need. All values are optional for PAPER.

| Variable | Default | Meaning |
|---|---|---|
| `MODE` | `PAPER` | `PAPER` or `LIVE` for Hyperliquid perps (LIVE also needs a budget and dashboard confirmation). |
| `LIVE_MAX_USD` | `0` | Hyperliquid LIVE budget in USD. `0` = LIVE off. |
| `HYPERLIQUID_MAIN_WALLET` | empty | Address of your main Hyperliquid account (public address). |
| `HYPERLIQUID_API_WALLET` | empty | Address of the API (agent) wallet. |
| `HYPERLIQUID_API_SECRET` | empty | Private key of the API (agent) wallet. Secret. |
| `LIVE_PERP_LEVERAGE` | `3` | Cross leverage set for LIVE perp orders. |
| `POLYMARKET_PRIVATE_KEY` | empty | Polygon signer private key for a trade-only wallet. Secret. |
| `POLYMARKET_FUNDER_ADDRESS` | empty | Polymarket proxy/funder address holding funds. |
| `POLYMARKET_SIGNATURE_TYPE` | auto | `0` EOA, `1` email/Magic proxy, `2` browser-wallet Safe, `3` deposit wallet. |
| `POLYMARKET_API_KEY` / `_SECRET` / `_PASSPHRASE` | empty | Optional L2 API credentials (derived automatically if absent). |
| `POLYMARKET_LIVE_ENABLED` | `0` | Must be exactly `1` before any real Polymarket order. |
| `POLYMARKET_LIVE_MAX_USD` | `0` | Total open Polymarket LIVE exposure cap. |
| `POLYMARKET_LIVE_MAX_BET_USD` | auto | Optional per-bet cap. |
| `POLY_MAX_PER_EXPIRY_DIRECTION` | `1` | Max Polymarket positions per expiry and direction (`0` disables). |
| `TELEGRAM_BOT_TOKEN` | empty | Your own Telegram bot token. Empty = Telegram off. |
| `TELEGRAM_CHAT_ID` | empty | Chat that receives Chief messages. |
| `CHIEF_HOURLY_ENABLED` | `1` | Hourly status reports on/off. |
| `CHIEF_HOURLY_START_HOUR` / `CHIEF_HOURLY_END_HOUR` | built-in | Hours (local time) when hourly reports run. |
| `TIMELESS_DASHBOARD_PORT` | `8787` | Dashboard port (localhost only). |
| `TIMELESS_DESK_DB` | `./db.sqlite` | Database path override (used by tests). |
| `TIMELESS_INTEL_SNAPSHOT`, `TIMELESS_POLY_INTEL_SNAPSHOT`, `TIMELESS_FUNDAMENTALS_CACHE`, `TIMELESS_MARKET_LOG` | in app folder | Paths for snapshot/cache/log files. |
| `FUNDAMENTALS_MACRO_GUARD` | `1` | Pause entries around scheduled macro releases. |
| `MACRO_GUARD_PRE_MIN` / `MACRO_GUARD_POST_MIN` | `15` | Minutes before/after a macro release to pause. |
| `FUNDAMENTALS_NEWS_GUARD` | `1` | News-shock guard on/off. |
| `NEWS_SHOCK_WINDOW_MIN` | `45` | News-shock window in minutes. |
| `PERPS_RED_STALE_HOLD_HOURS` | `12` | Close a losing perp held this long (`0` disables). |
| `PERPS_POLY_1H_VETO_PROB` | `0.70` | Polymarket 1h probability used to veto conflicting perp entries. |
| `TZ` | system | Time zone for schedules, e.g. `America/Mexico_City`. |

`macro_events.json` lists scheduled US macro releases; update the dates as they pass.

## Tests

```bash
venv/bin/pip install pytest
venv/bin/python -m pytest -q
python tests/scripts/kill_switch_check.py
python tests/scripts/strategy_refinements_check.py
```

Some older tests check constants or UI text from earlier versions (for example old price bands) and
fail against the current code. `tests/scripts/live_dry_run_check.py` needs your own Hyperliquid
keys and only signs orders locally (it sends none), so run it only if you want that check.

## License

MIT. See [LICENSE](LICENSE).


## Donations 

XMR  8BnEHoT9MBgQY6qLFuWDJT5ioyepJEmrpMgXDZBWe1mJ5XfJZsWLAkVgD9LwuvwV9oYZVQpHwzSej39fMAHV1tLWTFMf4Vq
