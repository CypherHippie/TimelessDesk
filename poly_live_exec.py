"""Guarded Polymarket LIVE CLOB execution engine for Timeless Desk (GB-38).

Wired and ready, but STRICTLY LOCKED: the desk stays in PAPER mode and
prediction_poly.PAPER_ONLY stays True. No Polymarket wallet is created or
connected by this module.

Wallet placeholders (NOT set anywhere yet; put them only in .env later, never in code):
  # POLYMARKET_PRIVATE_KEY=          # Polygon signer private key (trade-only wallet)
  # POLYMARKET_FUNDER_ADDRESS=       # Polymarket proxy/funder address holding USDC (optional for EOA)
  # POLYMARKET_SIGNATURE_TYPE=       # 0 = EOA, 1 = Polymarket email/Magic proxy, 2 = browser-wallet Gnosis Safe
  # POLYMARKET_API_KEY=              # optional L2 API creds (derived automatically if absent)
  # POLYMARKET_API_SECRET=
  # POLYMARKET_API_PASSPHRASE=
  # POLYMARKET_LIVE_ENABLED=0        # must be exactly "1" before any real Polymarket order can be sent

Safety guarantees (mirrors live_exec.py for Hyperliquid):
- NEVER prints, logs, or returns any Polymarket secret.
- GB-89: Polymarket LIVE is decoupled from the Hyperliquid Perps desk mode.
  desk_state.mode / live_max_usd are NOT consulted; Perps can stay 100% PAPER.
  A real order is only sent when dry_run is False AND ALL of:
    prediction_poly.PAPER_ONLY is False, POLYMARKET_LIVE_ENABLED == '1',
    POLYMARKET_LIVE_MAX_USD > 0 (independent Polymarket LIVE budget; default 0 = off),
    POLYMARKET_PRIVATE_KEY set, kill switch OFF, geoblock clear,
    installed CLOB SDK signs the production CLOB order version (see contract_compat),
    open live exposure + order <= POLYMARKET_LIVE_MAX_USD, real pUSD balance >= order.
  # POLYMARKET_LIVE_MAX_USD=0          # total open Polymarket LIVE exposure cap (USD)
  # POLYMARKET_LIVE_MAX_BET_USD=       # optional per-bet cap (default min(10, MAX/3))
- dry_run=True builds the exact order payload with ZERO network POSTs.
"""
import json
import math
import os
import re
import sys
import time

import requests

import db

BASE = os.path.dirname(os.path.abspath(__file__))
CLOB_HOST = "https://clob.polymarket.com"
POLYGON_CHAIN_ID = 137
GEOBLOCK_URL = "https://polymarket.com/api/geoblock"
GEOBLOCK_CACHE_SECONDS = 300.0

ENV_KEYS = ("POLYMARKET_PRIVATE_KEY", "POLYMARKET_FUNDER_ADDRESS", "POLYMARKET_SIGNATURE_TYPE",
            "POLYMARKET_API_KEY", "POLYMARKET_API_SECRET", "POLYMARKET_API_PASSPHRASE",
            "POLYMARKET_LIVE_ENABLED", "POLYMARKET_LIVE_MAX_USD", "POLYMARKET_LIVE_MAX_BET_USD")

_GEO_CACHE = {"t": 0.0, "res": None}
_SESSION = requests.Session()
_SESSION.headers.update({"User-Agent": "timeless-desk-poly-live/1.0"})
_CLIENT = {"client": None, "fp": None}


def _load_env():
    """Read Polymarket key=value pairs from .env (process env overrides). Never logs values."""
    env = {}
    try:
        with open(os.path.join(BASE, ".env"), encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    if k.strip() in ENV_KEYS:
                        env[k.strip()] = v.strip().strip('"').strip("'")
    except Exception:
        pass
    for k in ENV_KEYS:
        if os.environ.get(k):
            env[k] = os.environ[k].strip()
    return {k: v for k, v in env.items() if v}


def sdk_status():
    """(installed, version) for the CLOB SDK. GB-89: prefers py-clob-client-v2 (production CLOB V2);
    falls back to reporting the legacy py-clob-client. Never raises."""
    try:
        from py_clob_client_v2.client import ClobClient  # noqa: F401
        try:
            import importlib.metadata as md
            return True, "v2 " + md.version("py-clob-client-v2")
        except Exception:
            return True, "v2 unknown"
    except Exception:
        pass
    try:
        from py_clob_client.client import ClobClient  # noqa: F401
    except Exception as e:
        return False, "not installed (%s)" % type(e).__name__
    try:
        import importlib.metadata as md
        return True, md.version("py-clob-client") + " (legacy V1)"
    except Exception:
        return True, "unknown"


def _paper_only():
    try:
        import prediction_poly
        return bool(getattr(prediction_poly, "PAPER_ONLY", True))
    except Exception:
        return True


def _f(x, d=0.0):
    try:
        return float(x)
    except Exception:
        return d


# ------------------------------------------------------------------ geoblock
def check_geoblock(timeout=6.0, force=False):
    """GET Polymarket geoblock status (cached GEOBLOCK_CACHE_SECONDS). Fails closed on error."""
    now = time.time()
    if not force and _GEO_CACHE["res"] is not None and now - _GEO_CACHE["t"] < GEOBLOCK_CACHE_SECONDS:
        return dict(_GEO_CACHE["res"], cached=True)
    res = {"ok": False, "blocked": None, "country": None, "region": None, "error": None}
    try:
        for attempt in range(2):
            try:
                r = _SESSION.get(GEOBLOCK_URL, timeout=timeout)
                r.raise_for_status()
                break
            except (requests.ConnectionError, requests.Timeout):
                if attempt == 1:
                    raise
                time.sleep(0.5)
        d = r.json()
        res.update(ok=True, blocked=bool(d.get("blocked")), country=d.get("country"), region=d.get("region"))
    except Exception as e:
        res["error"] = "%s" % type(e).__name__
    _GEO_CACHE["t"] = now
    _GEO_CACHE["res"] = dict(res)
    return dict(res, cached=False)


# ------------------------------------------------------------------ wallet (never exposes secrets)
# GB-94: Polymarket deposit wallets (factory 0x00000000000Fb5C9ADea0298D729A0CB3823Cc07, deployed for
# accounts created on/after 4 May 2026) must sign orders as signature type 3 (POLY_1271). With type 1 the
# CLOB rejects every order: 400 "maker address not allowed, please use the deposit wallet flow".
DEPOSIT_WALLET_FACTORY = "fb5c9adea0298d729a0cb3823cc07"
_DEP_CACHE = {}


def _is_deposit_wallet(addr):
    """True if the funder bytecode embeds the Polymarket Deposit Wallet factory. Cached per address."""
    if not addr:
        return False
    a = str(addr).lower()
    if a in _DEP_CACHE:
        return _DEP_CACHE[a]
    try:
        code = _rpc("eth_getCode", [a, "latest"])
    except Exception:
        return False  # RPC unavailable: keep configured type, retry next call
    res = isinstance(code, str) and DEPOSIT_WALLET_FACTORY in code.lower()
    _DEP_CACHE[a] = res
    return res


def _effective_signature_type(sig, funder):
    if sig != 3 and funder and _is_deposit_wallet(funder):
        return 3
    return sig


def _safe_error(e, limit=220):
    """Exception name plus sanitized status_code/error_message (PolyApiException). Never includes secrets."""
    out = type(e).__name__
    status = getattr(e, "status_code", None)
    msg = getattr(e, "error_msg", None)
    if status is None and msg is None:
        return out
    try:
        msg = msg if isinstance(msg, str) else json.dumps(msg, default=str)
    except Exception:
        msg = str(msg)
    msg = re.sub(r"(?i)(api[_-]?key|secret|passphrase|authorization|signature|private[_-]?key)[\"\s]*[:=][\"\s]*[^,}&\s]+",
                 r"\1=[redacted]", msg or "")
    msg = re.sub(r"0x[0-9a-fA-F]{64,}", "0x[redacted]", msg)
    msg = " ".join(msg.split())[:limit]
    return "%s status_code=%s error_message=%s" % (out, status, msg)


def wallet_status():
    env = _load_env()
    try:
        sig = int(env.get("POLYMARKET_SIGNATURE_TYPE", "0"))
    except Exception:
        sig = 0
    sig = _effective_signature_type(sig, env.get("POLYMARKET_FUNDER_ADDRESS"))  # GB-94
    return {
        "configured": bool(env.get("POLYMARKET_PRIVATE_KEY")),
        "has_api_creds": all(env.get(k) for k in ("POLYMARKET_API_KEY", "POLYMARKET_API_SECRET",
                                                  "POLYMARKET_API_PASSPHRASE")),
        "signature_type": sig,
        "funder_set": bool(env.get("POLYMARKET_FUNDER_ADDRESS")),
    }


def _desk(conn):
    own = False
    if conn is None:
        conn = db.connect()
        own = True
    try:
        st = db.state(conn)
        if st is None:
            return {"mode": "PAPER", "live_max_usd": 0.0, "kill_switch": 0}
        return {"mode": (st["mode"] or "PAPER").strip().upper(), "live_max_usd": _f(st["live_max_usd"]),
                "kill_switch": int(st["kill_switch"] or 0)}
    finally:
        if own:
            conn.close()


# ------------------------------------------------------------------ readiness
# ------------------------------------------------------------------ GB-91 DB-backed Polymarket mode
def runtime_poly_state(conn=None):
    """DB-backed Polymarket runtime state. None means the database has not been migrated yet
    (legacy env configuration). Database errors other than a missing legacy schema fail closed."""
    own = False
    try:
        if conn is None:
            if not os.path.exists(db.DB_PATH):
                return None
            conn = db.connect()
            own = True
        try:
            return db.get_poly_runtime(conn)
        except Exception as e:
            if "no such table" in str(e).lower():
                return None
            raise
    finally:
        if own and conn is not None:
            conn.close()


def _disk_env():
    """Flags currently written in .env, read independently of process environment overrides."""
    out = {}
    try:
        with open(os.path.join(BASE, ".env"), encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    if k.strip() in ("POLYMARKET_LIVE_ENABLED", "PAPER_ONLY"):
                        out[k.strip()] = v.strip().strip('"').strip("'")
    except FileNotFoundError:
        pass
    return out


def _disk_paper_only():
    try:
        with open(os.path.join(BASE, "prediction_poly.py"), encoding="utf-8") as f:
            m = re.search(r"^PAPER_ONLY\s*=\s*([^#\r\n]+)", f.read(), re.M)
        return None if not m else m.group(1).strip() != "False"
    except Exception:
        return None


_STARTUP_DISK_PAPER_ONLY = _disk_paper_only()


def hard_lock_blockers(env=None):
    """Manual on-disk safety locks. The dashboard never releases these."""
    env = _load_env() if env is None else env
    out = []
    if _paper_only():
        out.append("prediction_poly.PAPER_ONLY=True (Polymarket safety lock)")
    elif _STARTUP_DISK_PAPER_ONLY is False and _disk_paper_only() is not False:
        out.append("prediction_poly.PAPER_ONLY=True on disk (Polymarket safety lock)")
    if env.get("POLYMARKET_LIVE_ENABLED") != "1":
        out.append("POLYMARKET_LIVE_ENABLED is not '1'")
    try:
        disk = _disk_env()
        if "POLYMARKET_LIVE_ENABLED" in disk and disk["POLYMARKET_LIVE_ENABLED"] != "1":
            msg = "POLYMARKET_LIVE_ENABLED is not '1'"
            if msg not in out:
                out.append(msg)
        if str(disk.get("PAPER_ONLY", "")).strip().lower() in ("1", "true", "yes", "on"):
            out.append("PAPER_ONLY=True in .env (Polymarket safety lock)")
    except Exception:
        out.append("Polymarket .env safety locks could not be read")
    return out


def migrate_runtime_state(conn=None):
    """One-time migration preserving the existing Polymarket configuration. Never touches Perps."""
    own = conn is None
    if own:
        conn = db.connect()
    try:
        db.ensure_poly_mode_columns(conn)
        cur = db.get_poly_runtime(conn)
        if cur is not None:
            return cur
        env = _load_env()
        mx = _env_float(env, "POLYMARKET_LIVE_MAX_USD", 0.0)
        bet = _env_float(env, "POLYMARKET_LIVE_MAX_BET_USD", 0.0) if "POLYMARKET_LIVE_MAX_BET_USD" in env else 0.0
        if bet <= 0:
            bet = min(10.0, mx / 3.0) if mx > 0 else 0.0
        bet = min(bet, mx)
        st = db.state(conn)
        live = (not _paper_only() and env.get("POLYMARKET_LIVE_ENABLED") == "1" and mx > 0
                and not (st and st["kill_switch"]))
        if not live:
            mx = bet = 0.0
        mode = "LIVE" if live else "PAPER"
        now = db.ts()
        conn.execute("BEGIN IMMEDIATE")
        try:
            changed = conn.execute(
                "UPDATE desk_state SET poly_mode=?, poly_live_max_usd=?, poly_live_max_bet_usd=?,"
                " poly_mode_changed_at=?, poly_mode_changed_by='migration' "
                "WHERE id=1 AND (poly_mode_changed_at IS NULL OR poly_mode_changed_at='')",
                (mode, mx, bet, now)).rowcount
            if changed:
                since = ""
                if live:
                    # Recover the start of the already-running live session for read-only display
                    # of earlier scan summaries. Historical rows themselves are not rewritten.
                    r = conn.execute(
                        "SELECT created_at FROM events WHERE kind='RESTART_PLANNED'"
                        " AND detail LIKE 'Arming Polymarket-only LIVE%' ORDER BY id DESC LIMIT 1").fetchone()
                    since = "; live scans since %s until %s" % (str(r[0])[:19], now[:19]) if r else ""
                db.event(conn, "POLY_MODE_CHANGE",
                         "Polymarket runtime initialized as %s (max $%.2f, per-bet $%.2f) by migration%s%s"
                         % (mode, mx, bet, " [LIVE]" if live else "", since))
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        return db.get_poly_runtime(conn)
    finally:
        if own:
            conn.close()


def _effective_caps(conn=None, env=None):
    env = _load_env() if env is None else env
    rt = runtime_poly_state(conn)
    if rt is not None:
        return rt["poly_live_max_usd"], rt["poly_live_max_bet_usd"]
    mx = _env_float(env, "POLYMARKET_LIVE_MAX_USD", 0.0)
    if "POLYMARKET_LIVE_MAX_BET_USD" in env:
        v = _env_float(env, "POLYMARKET_LIVE_MAX_BET_USD", 0.0)
        if v > 0:
            return mx, v
    return mx, (min(10.0, mx / 3.0) if mx > 0 else 0.0)


def live_readiness(conn=None, check_geo=True):
    """Report every blocker preventing real Polymarket orders. Read-only."""
    d = _desk(conn)
    env = _load_env()
    w = wallet_status()
    sdk_ok, sdk_ver = sdk_status()
    paper_only = _paper_only()
    blockers = []
    # GB-89: independent Polymarket-only gate. desk_state.mode / live_max_usd (Hyperliquid
    # Perps) are reported for display only and never gate Polymarket.
    rt = None
    rt_error = None
    try:
        rt = runtime_poly_state(conn)
    except Exception as e:
        rt_error = "Polymarket runtime state unavailable (%s)" % type(e).__name__
    if rt is not None:
        poly_budget = rt["poly_live_max_usd"]
        poly_bet = rt["poly_live_max_bet_usd"]
        blockers.extend(hard_lock_blockers(env))
        if rt["poly_mode"] != "LIVE":
            blockers.append("Polymarket is switched to PAPER in the dashboard")
    else:
        poly_budget = poly_live_max_usd(env)
        poly_bet = poly_live_max_bet_usd(env)
        if paper_only:
            blockers.append("prediction_poly.PAPER_ONLY=True (Polymarket safety lock)")
        if env.get("POLYMARKET_LIVE_ENABLED") != "1":
            blockers.append("POLYMARKET_LIVE_ENABLED is not '1'")
    if rt_error:
        poly_budget = poly_bet = 0.0
        blockers.append(rt_error)
    if poly_budget <= 0.0:
        blockers.append("POLYMARKET_LIVE_MAX_USD is $%.2f (must be > $0)" % poly_budget)
    if not w["configured"]:
        blockers.append("POLYMARKET_PRIVATE_KEY not set (no Polymarket wallet connected)")
    if d["kill_switch"]:
        blockers.append("kill switch is ACTIVE")
    if not sdk_ok:
        blockers.append("py-clob-client SDK %s" % sdk_ver)
    compat = contract_compat()
    if not compat["compatible"]:
        blockers.append("CLOB SDK incompatible: %s" % compat["reason"])
    geo = {"ok": None, "blocked": None, "country": None, "region": None, "error": None, "skipped": True}
    if check_geo:
        geo = check_geoblock()
        if not geo.get("ok"):
            blockers.append("geoblock check failed (%s)" % geo.get("error"))
        elif geo.get("blocked"):
            blockers.append("Polymarket geoblock: blocked in %s/%s" % (geo.get("country"), geo.get("region")))
    return {
        "ready": not blockers,
        "blockers": blockers,
        "sdk_installed": sdk_ok,
        "sdk_version": sdk_ver,
        "wallet_configured": w["configured"],
        "wallet": w,
        "geoblock": geo,
        "mode": d["mode"],
        "live_max_usd": d["live_max_usd"],
        "poly_paper_only": paper_only,
        "kill_switch": bool(d["kill_switch"]),
        "poly_live_max_usd": poly_budget,
        "poly_live_max_bet_usd": poly_bet,
        "poly_mode": rt["poly_mode"] if rt is not None else None,
        "poly_live_enabled": env.get("POLYMARKET_LIVE_ENABLED") == "1",
        "contract_compat": compat,
        "perps_mode": d["mode"],
        "perps_independent": True,
    }


def is_armed(conn=None, check_geo=False):
    """True only if every hard guard passes. Geoblock is re-checked right before any real POST."""
    return bool(live_readiness(conn, check_geo=check_geo)["ready"])


def live_enabled(conn=None):
    # GB-90: read-only status for the dashboard. False whenever any Polymarket LIVE lock is on.
    try:
        if not poly_live_armed_flags():
            return False
        return bool(is_armed(conn, check_geo=False))
    except Exception:
        return False


def _entry_guards(conn, size_usd=None):
    rd = live_readiness(conn, check_geo=True)
    blockers = list(rd["blockers"])
    # GB-89: per-order budget is enforced by live_order_size() (scales down, fails closed).
    return blockers


# ------------------------------------------------------------------ order payload
def build_order_payload(token_id, price, size_usd, order_type="GTC", post_only=True):
    """Validate inputs and build the exact maker BUY payload (shares floored to 2 decimals)."""
    if token_id is None or str(token_id).strip() == "":
        raise ValueError("token_id is required")
    try:
        price = float(price)
        size_usd = float(size_usd)
    except Exception:
        raise ValueError("price and size_usd must be numbers")
    if not (0.01 <= price <= 0.99):
        raise ValueError("price %.4f outside [0.01, 0.99]" % price)
    if not (size_usd > 0) or math.isinf(size_usd):
        raise ValueError("size_usd must be > 0")
    ot = str(order_type or "GTC").upper()
    if ot not in ("GTC", "GTD", "FOK", "FAK"):
        raise ValueError("unsupported order_type %r" % order_type)
    if post_only and ot not in ("GTC", "GTD"):
        raise ValueError("post_only orders must be GTC or GTD")
    price = round(price, 4)
    shares = math.floor(size_usd / price * 100.0 + 1e-9) / 100.0
    if shares <= 0:
        raise ValueError("size rounds to 0 shares")
    return {
        "token_id": str(token_id),
        "price": price,
        "size": round(shares, 2),
        "side": "BUY",
        "post_only": bool(post_only),
        "order_type": ot,
        "size_usd": round(size_usd, 4),
        "notional_usd": round(shares * price, 4),
    }


def _get_client():
    """Build an authenticated CLOB V2 ClobClient (only called after every guard passed).
    GB-89: uses the official py-clob-client-v2 SDK, which signs for the V2 exchanges
    (0xE111.../0xe222...) or, for Protocol V2 positions, Exchange V3 (0xe333...).
    The legacy V1 SDK is never used to send orders."""
    from py_clob_client_v2.client import ClobClient
    env = _load_env()
    key = env.get("POLYMARKET_PRIVATE_KEY")
    if not key:
        raise RuntimeError("POLYMARKET_PRIVATE_KEY not set")
    fp = hash(tuple(env.get(k, "") for k in ENV_KEYS))
    if _CLIENT["client"] is not None and _CLIENT["fp"] == fp:
        return _CLIENT["client"]
    w = wallet_status()
    client = ClobClient(CLOB_HOST, chain_id=POLYGON_CHAIN_ID, key=key,
                        signature_type=w["signature_type"],
                        funder=env.get("POLYMARKET_FUNDER_ADDRESS") or None)
    if w["has_api_creds"]:
        from py_clob_client_v2.clob_types import ApiCreds
        creds = ApiCreds(api_key=env["POLYMARKET_API_KEY"], api_secret=env["POLYMARKET_API_SECRET"],
                         api_passphrase=env["POLYMARKET_API_PASSPHRASE"])
    else:
        creds = client.create_or_derive_api_key()
    client.set_api_creds(creds)
    _CLIENT["client"], _CLIENT["fp"] = client, fp
    return client


def _order_asset(token_id):
    """GB-95: resolve the signing protocol per market. Protocol V2 markets use position_id,
    which makes the SDK sign for Exchange V3. Fail closed if the market cannot be resolved."""
    token_id = str(token_id)

    def ids(value):
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except ValueError:
                return []
        return [str(v) for v in value] if isinstance(value, (list, tuple)) else []

    try:
        for param in ("clob_token_ids", "position_ids"):
            for attempt in range(2):
                try:
                    r = _SESSION.get("https://gamma-api.polymarket.com/markets",
                                     params={param: token_id}, timeout=8.0)
                    r.raise_for_status()
                    break
                except (requests.ConnectionError, requests.Timeout):
                    if attempt == 1:
                        raise
                    time.sleep(0.5)
            markets = r.json()
            if not isinstance(markets, list):
                raise ValueError("unexpected market response")
            for m in markets:
                if not isinstance(m, dict):
                    continue
                tokens = ids(m.get("clobTokenIds"))
                positions = ids(m.get("positionIds"))
                if token_id not in tokens and token_id not in positions:
                    continue
                version = str(m.get("version") or "v1").lower()
                if version == "v2":
                    if token_id in positions:
                        return {"position_id": token_id}
                    idx = tokens.index(token_id)
                    if len(positions) != len(tokens) or not positions[idx]:
                        raise ValueError("Protocol V2 position id missing")
                    return {"position_id": positions[idx]}
                if version == "v1" and token_id in tokens:
                    return {"token_id": token_id}
                raise ValueError("unsupported market version or token")
        raise ValueError("market not found")
    except Exception as e:
        detail = str(e) if isinstance(e, ValueError) and not isinstance(e, json.JSONDecodeError) else type(e).__name__
        raise RuntimeError("Polymarket market version lookup failed: %s" % detail) from None


def place_maker_limit_buy(conn, token_id, price, size_usd, dry_run=True, order_type="GTC", post_only=True,
                          taker_fee_rate=None):
    """Post-only maker limit BUY on the Polymarket CLOB. dry_run=True by default (0 POSTs)."""
    try:
        payload = build_order_payload(token_id, price, size_usd, order_type, post_only)
    except ValueError as e:
        return {"ok": False, "dry_run": bool(dry_run), "http_posts": 0, "error": "invalid order: %s" % e}
    if dry_run:
        return {"ok": True, "dry_run": True, "http_posts": 0, "payload": payload}
    blockers = _entry_guards(conn, payload["size_usd"])
    if db.is_entries_paused(conn, "LIVE"):
        blockers = list(blockers) + ["LIVE entries paused"]
    if blockers:
        return {"ok": False, "dry_run": False, "http_posts": 0, "payload": payload,
                "error": "Polymarket LIVE guard blocked: " + "; ".join(blockers), "blockers": blockers}
    # GB-89: independent budget + real-balance sizing (only reached when fully armed).
    bal = real_collateral_balance()
    if not bal.get("ok"):
        return {"ok": False, "dry_run": False, "http_posts": 0, "payload": payload,
                "error": "Polymarket LIVE guard blocked: real pUSD balance unavailable (%s)" % bal.get("error"),
                "blockers": ["real pUSD balance unavailable"]}
    available = bal.get("pusd")
    if taker_fee_rate is not None and available is not None:
        # Reserve the taker fee so principal + fee cannot exceed the real balance.
        fee_ps = max(0.0, float(taker_fee_rate)) * payload["price"] * (1.0 - payload["price"])
        available = max(0.0, _f(available)) / (1.0 + fee_ps / payload["price"])
    sizing = live_order_size(conn, payload["size_usd"], payload["price"], real_balance=available)
    if not sizing["ok"]:
        return {"ok": False, "dry_run": False, "http_posts": 0, "payload": payload, "sizing": sizing,
                "error": "Polymarket LIVE guard blocked: " + sizing["reason"], "blockers": [sizing["reason"]]}
    if sizing["size_usd"] < payload["size_usd"] - 1e-9:
        payload = build_order_payload(token_id, price, sizing["size_usd"], order_type, post_only)
    try:
        from py_clob_client_v2.clob_types import OrderArgs, OrderType
        from py_clob_client_v2.order_builder.constants import BUY
        try:
            asset = _order_asset(payload["token_id"])
        except RuntimeError as e:
            return {"ok": False, "dry_run": False, "http_posts": 0, "payload": payload,
                    "error": str(e)}
        client = _get_client()
        signed = client.create_order(OrderArgs(**asset, price=payload["price"],
                                               size=payload["size"], side=BUY))
        # GB-91: a dashboard switch or kill switch during signing must stop this order.
        final = final_entry_blockers(conn, payload["size_usd"])
        if final:
            return {"ok": False, "dry_run": False, "http_posts": 0, "payload": payload,
                    "error": "Polymarket LIVE guard blocked: " + "; ".join(final), "blockers": final}
        resp = client.post_order(signed, getattr(OrderType, payload["order_type"]), post_only=payload["post_only"])
        oid = resp.get("orderID") if isinstance(resp, dict) else None
        ok = bool(resp.get("success", True)) if isinstance(resp, dict) else bool(resp)
        try:
            db.event(conn, "POLY_LIVE_ORDER", "%s BUY %s @ %.3f x %.2f sh -> %s" % (
                "taker FAK" if payload["order_type"] == "FAK" else "maker",
                payload["token_id"][:12], payload["price"], payload["size"], oid))
        except Exception:
            pass
        return {"ok": ok, "dry_run": False, "http_posts": 1, "payload": payload, "order_id": oid, "response": resp}
    except Exception as e:
        return {"ok": False, "dry_run": False, "http_posts": None, "payload": payload,
                "error": "Polymarket order failed: %s" % _safe_error(e)}


def live_taker_fill(order_id, condition_id, fee_rate):
    """Read-only reconciliation of a FAK BUY whose immediate response lacked fill details."""
    from py_clob_client_v2.clob_types import TradeParams
    import prediction_poly
    client = _get_client()
    trades = client.get_trades(TradeParams(market=str(condition_id))) or []
    shares = cost = fee = 0.0
    explicit = True
    for t in trades:
        if not isinstance(t, dict) or str(t.get("taker_order_id")) != str(order_id):
            continue
        if str(t.get("status") or "").upper() in ("FAILED", "REJECTED"):
            continue
        q = float(t.get("size") or 0)
        p = float(t.get("price") or 0)
        if q <= 0 or p <= 0:
            continue
        shares += q
        cost += q * p
        f = t.get("fee")
        if f is not None and f != "":
            fee += float(f)
        else:
            explicit = False
            fee += q * prediction_poly.taker_fee_per_share(fee_rate, p)
    if shares > 0:
        return {"filled": shares, "price": cost / shares, "cost": cost, "fee": fee,
                "fee_source": "exchange trades" if explicit else "market fee schedule",
                "terminal": True, "status": "CLOSED"}
    data = client.get_order(str(order_id))
    if isinstance(data, dict) and data:
        matched = float(data.get("size_matched") or 0)
        status = str(data.get("status") or "").upper().replace("ORDER_STATUS_", "")
        if matched <= 0 and (status.startswith("CANCEL") or status in ("EXPIRED", "CLOSED", "INVALID", "UNMATCHED")):
            return {"filled": 0.0, "price": 0.0, "terminal": True, "status": status}
    raise RuntimeError("Polymarket FAK fill details unavailable")


def live_order_fill(order_id, condition_id=None, cancelled=False):
    """GB-96: read-only actual fill state of a Polymarket order. Raises if unknown."""
    oid = str(order_id)
    client = _get_client()
    data = client.get_order(oid)
    if not isinstance(data, dict) or not data:
        from py_clob_client_v2.clob_types import OpenOrderParams, TradeParams
        opened = client.get_open_orders(OpenOrderParams(id=oid)) or []
        data = next((x for x in opened if isinstance(x, dict) and str(x.get("id")) == oid), None)
        if data is None:
            trades = client.get_trades(TradeParams(market=str(condition_id))) if condition_id else []
            shares = 0.0
            cost = 0.0
            for t in trades or []:
                if not isinstance(t, dict) or str(t.get("status") or "").upper() == "FAILED":
                    continue
                matched = False
                for mo in t.get("maker_orders") or []:
                    if str(mo.get("order_id")) == oid:
                        q = float(mo.get("matched_amount") or 0)
                        shares += q
                        cost += q * float(mo.get("price") or t.get("price") or 0)
                        matched = True
                if not matched and str(t.get("taker_order_id")) == oid:
                    q = float(t.get("size") or 0)
                    shares += q
                    cost += q * float(t.get("price") or 0)
            if shares > 0:
                # Order is no longer open; record the confirmed traded quantity.
                return {"status": "CLOSED", "filled": shares, "original": shares,
                        "price": cost / shares, "terminal": True}
            if cancelled:
                # The exchange confirmed cancellation and no matching trades exist.
                return {"status": "CANCELED", "filled": 0.0, "original": 0.0,
                        "price": 0.0, "terminal": True}
            raise RuntimeError("Polymarket order status unavailable")
    if data.get("size_matched") is None:
        raise RuntimeError("Polymarket order fill quantity unavailable")
    filled = float(data.get("size_matched") or 0)
    original = float(data.get("original_size") or 0)
    price = float(data.get("price") or 0)
    if not all(math.isfinite(x) and x >= 0 for x in (filled, original, price)):
        raise RuntimeError("Polymarket order fill data invalid")
    status = str(data.get("status") or "").upper()
    if status.startswith("ORDER_STATUS_"):
        status = status[len("ORDER_STATUS_"):]
    full = filled > 0 and ((original > 0 and filled + 1e-8 >= original) or status == "MATCHED")
    terminal = full or status.startswith("CANCEL") or status in ("EXPIRED", "CLOSED", "INVALID")
    return {"status": status, "filled": filled, "original": original, "price": price, "terminal": terminal}


def final_entry_blockers(conn, size_usd):
    """Fast local re-check immediately before sending a real order."""
    own = False
    try:
        if conn is None:
            conn = db.connect()
            own = True
        rt = runtime_poly_state(conn)
        if rt is None:
            return []
        out = list(hard_lock_blockers())
        if rt["poly_mode"] != "LIVE":
            out.append("Polymarket is switched to PAPER in the dashboard")
        st = db.state(conn)
        if st is None or st["kill_switch"]:
            out.append("kill switch is ACTIVE")
        elif db.is_entries_paused(conn, "LIVE"):
            out.append("LIVE entries paused")
        if rt["poly_mode"] == "LIVE":
            if float(size_usd) > rt["poly_live_max_bet_usd"] + 0.01:
                out.append("order exceeds the current Polymarket per-bet cap")
            if open_live_exposure(conn) + float(size_usd) > rt["poly_live_max_usd"] + 0.01:
                out.append("order exceeds the current Polymarket total cap")
        return out
    except Exception as e:
        return ["Polymarket runtime state unavailable (%s)" % type(e).__name__]
    finally:
        if own and conn is not None:
            conn.close()


def cancel_resting_live_orders(conn, reason):
    """Cancel only resting Polymarket orders recorded by this desk. Filled positions are kept.
    Failed cancellations stay PENDING so the desk can retry."""
    result = {"cancelled": 0, "failed": 0, "errors": []}
    try:
        cols = [r[1] for r in conn.execute("PRAGMA table_info(prediction_poly_orders)").fetchall()]
        if "live_order_id" not in cols:
            return result
        rows_ = conn.execute("SELECT id, live_order_id FROM prediction_poly_orders WHERE status='PENDING'"
                             " AND live_order_id IS NOT NULL AND TRIM(live_order_id)<>''").fetchall()
    except Exception as e:
        result["errors"].append(type(e).__name__)
        return result
    for r in rows_:
        rid, oid = _row_get(r, "id", 0), str(_row_get(r, "live_order_id", 1))
        c = cancel_order(conn, oid, dry_run=False, emergency=True)
        resp = c.get("response") if isinstance(c, dict) else None
        rejected = isinstance(resp, dict) and isinstance(resp.get("not_canceled"), dict) and oid in resp["not_canceled"]
        if c.get("ok") and not c.get("noop") and not rejected:
            # GB-96: if any shares filled before cancellation, leave the row pending for the
            # engine to record the actual fill. Unknown state is also reconciled by the engine.
            row = conn.execute("SELECT condition_id FROM prediction_poly_orders WHERE id=?", (rid,)).fetchone()
            try:
                info = live_order_fill(oid, _row_get(row, "condition_id", 0) if row is not None else None, cancelled=True)
            except Exception:
                info = None
            if info is not None and info["terminal"] and info["filled"] <= 0:
                conn.execute("UPDATE prediction_poly_orders SET status='EXPIRED', status_epoch=?, note=?"
                             " WHERE id=? AND status='PENDING'", (time.time(), str(reason)[:200], rid))
            else:
                conn.execute("UPDATE prediction_poly_orders SET note=? WHERE id=? AND status='PENDING'",
                             ("cancel requested: " + str(reason)[:160], rid))
            result["cancelled"] += 1
        else:
            result["failed"] += 1
            result["errors"].append(str(c.get("error") or "exchange did not cancel order")[:160])
    if result["cancelled"] or result["failed"]:
        db.event(conn, "POLY_LIVE_CANCEL", "%s: cancelled %d resting live order(s), %d failed"
                 % (reason, result["cancelled"], result["failed"]))
    return result


def arming_preflight(conn):
    """Fresh checks required before the dashboard may arm Polymarket LIVE.
    Independent of the current Polymarket runtime mode and of Hyperliquid Perps."""
    blockers = []
    checks = []

    def add(cid, label, ok, detail):
        checks.append({"id": cid, "label": label, "ok": bool(ok), "detail": str(detail)})
        if not ok:
            blockers.append("%s: %s" % (label, detail))

    env = _load_env()
    locks = hard_lock_blockers(env)
    add("locks", "Safety locks", not locks, "; ".join(locks) if locks else "Manual safety locks released")
    try:
        st = db.state(conn)
        killed = st is None or bool(st["kill_switch"])
    except Exception:
        killed = True
    add("kill_switch", "Kill switch", not killed, "Kill switch is ACTIVE" if killed else "Clear")
    w = check_wallet(check_clob_version=True)
    add("wallet", "Wallet", bool(w.get("wallet_configured")) and not w.get("error") and _f(w.get("pusd")) > 0,
        ("$%.2f pUSD" % _f(w.get("pusd"))) if not w.get("error") and w.get("wallet_configured")
        else (w.get("error") or "Polymarket wallet not configured"))
    approvals = w.get("approvals") or []
    n = sum(1 for a in approvals if a.get("max_approved"))
    add("approvals", "pUSD approvals", len(approvals) == len(PUSD_SPENDERS) and n == len(PUSD_SPENDERS),
        "%d/%d max approvals" % (n, len(PUSD_SPENDERS)))
    geo = check_geoblock(force=True)
    geo_ok = bool(geo.get("ok")) and geo.get("blocked") is False
    add("geoblock", "Geoblock", geo_ok, "Clear (%s/%s)" % (geo.get("country"), geo.get("region")) if geo_ok
        else ("Blocked (%s/%s)" % (geo.get("country"), geo.get("region")) if geo.get("ok")
              else "Geoblock check failed (%s)" % geo.get("error")))
    compat = w.get("contract_compat") or contract_compat()
    ver = w.get("clob_server_version")
    add("clob", "CLOB V2", bool(compat.get("compatible")) and ver == 2,
        "%s; server version %s" % (compat.get("reason") or "unknown SDK", ver if ver is not None else "unavailable"))
    return {"ready": not blockers, "blockers": blockers, "checks": checks,
            "wallet_pusd": w.get("pusd"), "checked_at": db.ts()}


# ------------------------------------------------------------------ cancels
def _cancel_guards(conn, emergency):
    """Cancels reduce risk: allowed while the kill switch is on or after it reverted mode to PAPER,
    but still require the Polymarket live lock to be released and a wallet."""
    env = _load_env()
    blockers = []
    if _paper_only():
        blockers.append("prediction_poly.PAPER_ONLY=True (Polymarket safety lock)")
    if env.get("POLYMARKET_LIVE_ENABLED") != "1":
        blockers.append("POLYMARKET_LIVE_ENABLED is not '1'")
    if not wallet_status()["configured"]:
        blockers.append("POLYMARKET_PRIVATE_KEY not set (no Polymarket wallet connected)")
    # GB-89: cancels are independent of desk_state.mode / live_max_usd (Perps) and of
    # POLYMARKET_LIVE_MAX_USD, so resting live orders can always be cancelled cleanly
    # even if the Polymarket budget was lowered to 0. Kill switch never blocks cancels.
    return blockers


def cancel_ready():
    """True if a real cancel could be sent at all (used by killswitch to skip entirely in PAPER)."""
    return not _cancel_guards(None, emergency=True)


def cancel_order(conn, order_id, dry_run=True, emergency=False):
    if dry_run:
        return {"ok": True, "dry_run": True, "http_posts": 0, "noop": True, "order_id": order_id}
    blockers = _cancel_guards(conn, emergency)
    if blockers:
        return {"ok": False, "dry_run": False, "http_posts": 0, "noop": True, "order_id": order_id,
                "error": "Polymarket cancel skipped (not armed): " + "; ".join(blockers)}
    if not order_id:
        return {"ok": False, "dry_run": False, "http_posts": 0, "error": "order_id required"}
    try:
        from py_clob_client_v2.clob_types import OrderPayload
        resp = _get_client().cancel_order(OrderPayload(orderID=str(order_id)))
        return {"ok": True, "dry_run": False, "http_posts": 1, "order_id": order_id, "response": resp}
    except Exception as e:
        return {"ok": False, "dry_run": False, "order_id": order_id, "error": "cancel failed: %s" % _safe_error(e)}


def cancel_all_orders(conn, dry_run=True, emergency=False):
    if dry_run:
        return {"ok": True, "dry_run": True, "http_posts": 0, "noop": True, "cancelled": 0}
    blockers = _cancel_guards(conn, emergency)
    if blockers:
        return {"ok": False, "dry_run": False, "http_posts": 0, "noop": True, "cancelled": 0,
                "error": "Polymarket cancel_all skipped (not armed): " + "; ".join(blockers)}
    try:
        resp = _get_client().cancel_all()
        n = len(resp.get("canceled") or []) if isinstance(resp, dict) else 0
        return {"ok": True, "dry_run": False, "http_posts": 1, "cancelled": n, "response": resp}
    except Exception as e:
        return {"ok": False, "dry_run": False, "cancelled": 0, "error": "cancel_all failed: %s" % _safe_error(e)}


# ------------------------------------------------------------------ GB-89 independent Polymarket LIVE budget
MIN_LIVE_ORDER_USD = 5.0
MIN_LIVE_SHARES = 5.0
BALANCE_CACHE_SECONDS = 20.0
_BAL_CACHE = {"t": 0.0, "res": None, "addr": None}


def _env_float(env, key, default=0.0):
    raw = env.get(key)
    if raw is None or str(raw).strip() == "":
        return default
    try:
        v = float(str(raw).strip())
    except Exception:
        return default
    if math.isnan(v) or math.isinf(v) or v < 0:
        return default
    return v


def poly_live_max_usd(env=None, conn=None):
    """Total open Polymarket LIVE exposure cap. Default 0.0 = disabled (fails closed).
    Explicit env dictionaries are parsed as given; otherwise the migrated DB state wins."""
    if conn is not None or env is None:
        try:
            return _effective_caps(conn, env)[0]
        except Exception:
            return 0.0
    return _env_float(env, "POLYMARKET_LIVE_MAX_USD", 0.0)


def poly_live_max_bet_usd(env=None, conn=None):
    """POLYMARKET_LIVE_MAX_BET_USD, default min(10.0, POLYMARKET_LIVE_MAX_USD / 3) when budget > 0, else 0."""
    if conn is not None or env is None:
        try:
            return _effective_caps(conn, env)[1]
        except Exception:
            return 0.0
    mx = poly_live_max_usd(env)
    if "POLYMARKET_LIVE_MAX_BET_USD" in env:
        v = _env_float(env, "POLYMARKET_LIVE_MAX_BET_USD", 0.0)
        if v > 0:
            return v
    return min(10.0, mx / 3.0) if mx > 0 else 0.0


def poly_live_armed_flags():
    """True only when the two Polymarket locks are released (PAPER_ONLY False and env flag '1')."""
    env = _load_env()
    return (not _paper_only()) and env.get("POLYMARKET_LIVE_ENABLED") == "1"


def _row_get(row, key, idx):
    try:
        return row[key]
    except Exception:
        return row[idx]


def open_live_exposure(conn):
    """Sum of size_usd of live Polymarket orders still resting (PENDING) or filled into an OPEN position.
    Only rows with a stored live_order_id count. Raises on DB errors so callers fail closed."""
    own = False
    if conn is None:
        conn = db.connect()
        own = True
    try:
        cols = [r[1] for r in conn.execute("PRAGMA table_info(prediction_poly_orders)").fetchall()]
        if "live_order_id" not in cols:
            return 0.0
        rows = conn.execute("SELECT status, size_usd, note FROM prediction_poly_orders"
                            " WHERE live_order_id IS NOT NULL AND TRIM(live_order_id) <> ''").fetchall()
        total = 0.0
        for r in rows:
            status = str(_row_get(r, "status", 0) or "").upper()
            size = _f(_row_get(r, "size_usd", 1))
            if status == "PENDING":
                total += size
            elif status == "FILLED":
                m = re.search(r"position #(\d+)", str(_row_get(r, "note", 2) or ""))
                if not m:
                    total += size  # unknown position -> count it (conservative)
                    continue
                p = conn.execute("SELECT status FROM positions WHERE id=?", (int(m.group(1)),)).fetchone()
                if p is None or str(_row_get(p, "status", 0) or "").upper() == "OPEN":
                    total += size
        return round(total, 6)
    finally:
        if own:
            conn.close()


def min_exec_usd(price):
    """Smallest order that clears both the $5 desk minimum and Polymarket's 5-share minimum."""
    try:
        price = float(price)
    except Exception:
        price = 0.0
    return max(MIN_LIVE_ORDER_USD, round(5.05 * price, 2)) if price > 0 else MIN_LIVE_ORDER_USD


def live_order_size(conn, paper_bet_size, price, real_balance=None, env=None):
    """GB-89 live sizing: min(paper_bet_size, per_bet_cap, remaining_budget, real_balance).
    Fails closed (ok=False) when the budget is 0, exposure can't be read, or the capped size
    would fall below the $5 / 5-share executable minimum. Never used in PAPER mode."""
    env = _load_env() if env is None else env
    out = {"ok": False, "size_usd": 0.0, "reason": "", "paper_bet_size": _f(paper_bet_size)}
    paper = _f(paper_bet_size)
    try:
        mx, bet = _effective_caps(conn, env)
    except Exception as e:
        out["reason"] = "Polymarket runtime state unavailable (%s)" % type(e).__name__
        return out
    out.update(poly_live_max_usd=mx, per_bet_cap=bet)
    if mx <= 0.0:
        out["reason"] = "POLYMARKET_LIVE_MAX_USD is $%.2f (must be > $0)" % mx
        return out
    if paper <= 0.0:
        out["reason"] = "paper bet size is $%.2f" % paper
        return out
    try:
        exposure = open_live_exposure(conn)
    except Exception as e:
        out["reason"] = "open live exposure unavailable (%s)" % type(e).__name__
        return out
    remaining = max(0.0, mx - exposure)
    out.update(open_live_exposure=exposure, remaining_budget=round(remaining, 6))
    caps = [paper, bet, remaining]
    if real_balance is not None:
        rb = max(0.0, _f(real_balance))
        out["real_balance"] = rb
        caps.append(rb)
    size = math.floor(min(caps) * 100.0 + 1e-9) / 100.0
    floor = min_exec_usd(price)
    out.update(size_usd=size, min_exec_usd=floor)
    if size + 1e-9 < floor:
        out["reason"] = ("capped live size $%.2f < executable minimum $%.2f (remaining budget $%.2f%s)"
                         % (size, floor, remaining,
                            "" if real_balance is None else ", real pUSD $%.2f" % out["real_balance"]))
        return out
    out["ok"] = True
    out["scaled_down"] = size < paper - 1e-9
    return out


# ------------------------------------------------------------------ GB-89 read-only Polygon wallet reads
POLYGON_RPCS = ("https://polygon-rpc.com", "https://polygon-bor.publicnode.com", "https://1rpc.io/matic")
PUSD = "0xC011a7E12a19f7B1f670d46F03B03f3342E82DFB"
USDCE = "0x2791Bca1f2de4661ED88A30C99A7a9449Aa84174"
USDC_NATIVE = "0x3c499c542cEF5E3811e1192ce70d8cC03d5c3359"
CTF = "0x4D97DCd97eC945f40cF65F87097ACe5EA0476045"
PUSD_SPENDERS = (
    ("CTF Exchange V2", "0xE111180000d2663C0091e4f400237545B87B996B"),
    ("Neg Risk CTF Exchange V2", "0xe2222d279d744050d28e00520010520000310F59"),
    ("Neg Risk Adapter", "0xd91E80cF2E7be2e162c6513ceD06f1dD0dA35296"),
    ("ExchangeV3 (Poly v2 positions)", "0xe3333700cA9d93003F00f0F71f8515005F6c00Aa"),
)
MAX_UINT256 = 2 ** 256 - 1


def _rpc(method, params, timeout=8.0):
    last = None
    for url in POLYGON_RPCS:
        try:
            r = _SESSION.post(url, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
                              timeout=timeout)
            r.raise_for_status()
            d = r.json()
            if "result" in d and d["result"] is not None:
                return d["result"]
            last = "rpc error"
        except Exception as e:
            last = type(e).__name__
    raise RuntimeError("polygon rpc failed (%s)" % last)


def _pad(addr):
    return str(addr).lower().replace("0x", "").rjust(64, "0")


def _eth_call(to, data):
    return int(_rpc("eth_call", [{"to": to, "data": data}, "latest"]), 16)


def erc20_balance(token, owner):
    return _eth_call(token, "0x70a08231" + _pad(owner)) / 1e6


def erc20_allowance(token, owner, spender):
    return _eth_call(token, "0xdd62ed3e" + _pad(owner) + _pad(spender))


def ctf_is_approved_for_all(owner, operator):
    return bool(_eth_call(CTF, "0xe985e9c5" + _pad(owner) + _pad(operator)))


def wallet_public_address():
    """Public address that holds collateral: funder if set, else the address derived from the key.
    The key is used only in memory to derive the address and is never returned or printed."""
    env = _load_env()
    if env.get("POLYMARKET_FUNDER_ADDRESS"):
        return env["POLYMARKET_FUNDER_ADDRESS"]
    key = env.get("POLYMARKET_PRIVATE_KEY")
    if not key:
        return None
    from eth_account import Account
    return Account.from_key(key).address


def real_collateral_balance(force=False):
    """Read-only pUSD balance of the Polymarket wallet (cached BALANCE_CACHE_SECONDS). Never raises."""
    try:
        addr = wallet_public_address()
    except Exception as e:
        return {"ok": False, "error": "address unavailable (%s)" % type(e).__name__}
    if not addr:
        return {"ok": False, "error": "no Polymarket wallet configured"}
    now = time.time()
    c = _BAL_CACHE
    if not force and c["res"] is not None and c["addr"] == addr and now - c["t"] < BALANCE_CACHE_SECONDS:
        return dict(c["res"], cached=True)
    try:
        res = {"ok": True, "address": addr, "pusd": round(erc20_balance(PUSD, addr), 6), "error": None}
    except Exception as e:
        return {"ok": False, "address": addr, "error": str(e)[:120]}
    c.update(t=now, res=dict(res), addr=addr)
    return dict(res, cached=False)


# ------------------------------------------------------------------ GB-89 CLOB contract / SDK compatibility
V1_EXCHANGES = {"exchange": "0x4bFb41d5B3570DeFd03C39a9A4D8dE6Bd8B8982E",
                "neg_risk_exchange": "0xC5d563A36AE78145C45a50134d48A1215220f80a"}
V2_EXCHANGES = {"exchange_v2": "0xE111180000d2663C0091e4f400237545B87B996B",
                "neg_risk_exchange_v2": "0xe2222d279d744050d28e00520010520000310F59"}


def _pkg_version(name):
    try:
        import importlib.metadata as md
        return md.version(name)
    except Exception:
        return None


def contract_compat():
    """Local, offline check: can the installed SDK sign orders the production CLOB accepts?
    Polymarket CLOB V2 (live since 2026-04-28) requires py-clob-client-v2, which signs EIP-712
    domain version "2" against exchange_v2 0xE111.../0xe222.... Legacy py-clob-client (<=0.34.6)
    signs V1 orders against 0x4bFb.../0xC5d5... and is rejected by production. Never raises."""
    v1 = _pkg_version("py-clob-client")
    v2 = _pkg_version("py-clob-client-v2")
    out = {"py_clob_client": v1, "py_clob_client_v2": v2, "compatible": False, "reason": "",
           "v1_signing_exchange": None, "v1_signing_neg_risk_exchange": None,
           "required_exchange_v2": V2_EXCHANGES["exchange_v2"],
           "required_neg_risk_exchange_v2": V2_EXCHANGES["neg_risk_exchange_v2"],
           "collateral_pusd": PUSD}
    try:
        from py_clob_client.config import get_contract_config
        cfg = get_contract_config(POLYGON_CHAIN_ID, False)
        ncfg = get_contract_config(POLYGON_CHAIN_ID, True)
        out["v1_signing_exchange"] = cfg.exchange
        out["v1_signing_neg_risk_exchange"] = ncfg.exchange
        out["v1_collateral"] = cfg.collateral
    except Exception:
        pass
    out["execution_sdk"] = "py-clob-client-v2" if v2 else None
    if v2:
        try:
            from py_clob_client_v2.config import get_contract_config as v2cfg
            c = v2cfg(POLYGON_CHAIN_ID)
            ok = (str(getattr(c, "exchange_v2", "")).lower() == V2_EXCHANGES["exchange_v2"].lower()
                  and str(getattr(c, "neg_risk_exchange_v2", "")).lower() == V2_EXCHANGES["neg_risk_exchange_v2"].lower())
            out["compatible"] = ok
            out["reason"] = "py-clob-client-v2 %s signs V2 orders" % v2 if ok else "py-clob-client-v2 contract config mismatch"
            return out
        except Exception as e:
            out["reason"] = "py-clob-client-v2 config unreadable (%s)" % type(e).__name__
            return out
    out["reason"] = ("py-clob-client-v2 not installed; legacy py-clob-client %s signs V1 orders"
                     " (0x4bFb.../0xC5d5..., domain v1, USDC.e) which production CLOB V2 rejects"
                     % (v1 or "not installed"))
    return out


def clob_server_version(timeout=6.0):
    """GET /version on the CLOB (read-only). Returns int or None."""
    try:
        r = _SESSION.get(CLOB_HOST + "/version", timeout=timeout)
        r.raise_for_status()
        return int(r.json().get("version"))
    except Exception:
        return None


def check_wallet(check_clob_version=True):
    """Read-only wallet report for --check-wallet. Never includes the private key."""
    rep = {"read_only": True, "wallet_configured": wallet_status()["configured"], "address": None}
    try:
        addr = wallet_public_address()
    except Exception as e:
        addr = None
        rep["error"] = "address derivation failed (%s)" % type(e).__name__
    rep["address"] = addr
    rep["funder_set"] = wallet_status()["funder_set"]
    rep["signature_type"] = wallet_status()["signature_type"]
    if addr:
        try:
            rep["pol_gas"] = round(int(_rpc("eth_getBalance", [addr, "latest"]), 16) / 1e18, 6)
            rep["tx_count_nonce"] = int(_rpc("eth_getTransactionCount", [addr, "latest"]), 16)
            rep["pusd"] = round(erc20_balance(PUSD, addr), 6)
            rep["usdc_e"] = round(erc20_balance(USDCE, addr), 6)
            rep["usdc_native"] = round(erc20_balance(USDC_NATIVE, addr), 6)
            appr = []
            for name, sp in PUSD_SPENDERS:
                a = erc20_allowance(PUSD, addr, sp)
                appr.append({"spender": name, "address": sp, "pusd_allowance_raw": str(a),
                             "max_approved": a >= MAX_UINT256,
                             "ctf_approved_for_all": ctf_is_approved_for_all(addr, sp)})
            rep["approvals"] = appr
            rep["all_max_approved"] = all(x["max_approved"] for x in appr)
            rep["all_ctf_approved"] = all(x["ctf_approved_for_all"] for x in appr)
        except Exception as e:
            rep["error"] = "on-chain read failed: %s" % str(e)[:120]
    rep["contract_compat"] = contract_compat()
    if check_clob_version:
        rep["clob_server_version"] = clob_server_version()
    env = _load_env()
    rep["locks"] = {
        "prediction_poly.PAPER_ONLY": _paper_only(),
        "POLYMARKET_LIVE_ENABLED": env.get("POLYMARKET_LIVE_ENABLED", "unset"),
        "POLYMARKET_LIVE_MAX_USD": poly_live_max_usd(env),
        "POLYMARKET_LIVE_MAX_BET_USD": poly_live_max_bet_usd(env),
    }
    try:
        d = _desk(None)
        rep["perps_desk_mode"] = d["mode"]
        rep["perps_live_max_usd"] = d["live_max_usd"]
    except Exception:
        pass
    return rep


def _main(argv):
    if "--check-wallet" in argv:
        print(json.dumps(check_wallet(check_clob_version="--no-network" not in argv), indent=2, sort_keys=True))
        return 0
    if "--contract-check" in argv:
        print(json.dumps(contract_compat(), indent=2, sort_keys=True))
        return 0
    print("usage: python poly_live_exec.py --check-wallet [--no-network] | --contract-check")
    return 0


if __name__ == "__main__":
    sys.exit(_main(sys.argv[1:]))


# ---------------------------------------------------------------- GB-98: 1:1 Polymarket sync & LIVE settle
def conditional_token_balance(token_id):
    """Read-only conditional token balance in shares (6-decimal USDC shares -> float)."""
    from py_clob_client_v2.clob_types import BalanceAllowanceParams, AssetType
    client = _get_client()
    res = client.get_balance_allowance(BalanceAllowanceParams(
        asset_type=AssetType.CONDITIONAL, token_id=str(token_id)))
    if not isinstance(res, dict) or res.get("balance") is None:
        raise RuntimeError("conditional balance unavailable")
    balance = float(res["balance"]) / 1e6
    if balance > 0.01:
        return balance
    # Protocol V2 positions can report zero through the CLOB balance endpoint.
    # Confirm against the public Data API before treating the wallet as empty.
    funder = _funder_lower()
    if not funder:
        return balance
    params = {"user": funder}
    try:
        for _ in range(10):
            r = _SESSION.get("https://data-api.polymarket.com/v2/positions", params=params, timeout=10)
            r.raise_for_status()
            d = r.json()
            if not isinstance(d, dict) or not isinstance(d.get("data"), list):
                raise RuntimeError("unexpected Polymarket positions response")
            for x in d["data"]:
                if isinstance(x, dict) and str(x.get("token_id") or "") == str(token_id):
                    v = float(x.get("current_size") or 0)
                    if not math.isfinite(v) or v < 0:
                        raise RuntimeError("invalid Polymarket position size")
                    return max(balance, v)
            pg = d.get("pagination") or {}
            if not isinstance(pg, dict):
                break
            cursor = pg.get("next_cursor") or pg.get("nextCursor")
            if not cursor:
                break
            params = {"user": funder, "cursor": cursor}
        return balance
    except Exception as e:
        raise RuntimeError("conditional balance confirmation unavailable (%s)" % type(e).__name__) from None


def _funder_lower():
    addr = wallet_public_address() or ""
    return addr.strip().lower()


def token_sell_fills(token_id, since_epoch=None):
    """Return confirmed SELL fills by our funder for token_id from Polymarket CLOB V2."""
    from py_clob_client_v2.clob_types import TradeParams
    client = _get_client()
    funder = _funder_lower()
    trades = client.get_trades(TradeParams(asset_id=str(token_id))) or []
    shares = 0.0
    proceeds = 0.0
    fees = 0.0
    last_ts = 0.0
    tx_hash = ""
    for t in trades:
        if not isinstance(t, dict):
            continue
        if str(t.get("status") or "").upper() in ("FAILED", "REJECTED"):
            continue
        mt = float(t.get("match_time") or 0)
        if since_epoch and mt and mt < float(since_epoch) - 5.0:
            continue
        # Case 1: we were the TAKER selling
        trader_side = str(t.get("trader_side") or "").upper()
        side = str(t.get("side") or "").upper()
        maker_addr = str(t.get("maker_address") or "").strip().lower()
        matched_here = False
        if trader_side == "TAKER" and side == "SELL" and (not funder or maker_addr == funder):
            sz = float(t.get("size") or 0)
            px = float(t.get("price") or 0)
            bps = float(t.get("fee_rate_bps") or 0)
            if sz > 0:
                shares += sz
                proceeds += sz * px
                fees += sz * px * (bps / 10000.0)
                if mt >= last_ts:
                    last_ts = mt
                    tx_hash = str(t.get("transaction_hash") or "")
                matched_here = True
        if not matched_here:
            # Case 2: we were a MAKER selling inside maker_orders
            for mo in (t.get("maker_orders") or []):
                if not isinstance(mo, dict):
                    continue
                if str(mo.get("side") or "").upper() != "SELL":
                    continue
                if funder and str(mo.get("maker_address") or "").strip().lower() != funder:
                    continue
                sz = float(mo.get("matched_amount") or 0)
                px = float(mo.get("price") or t.get("price") or 0)
                bps = float(mo.get("fee_rate_bps") or t.get("fee_rate_bps") or 0)
                if sz > 0:
                    shares += sz
                    proceeds += sz * px
                    fees += sz * px * (bps / 10000.0)
                    if mt >= last_ts:
                        last_ts = mt
                        tx_hash = str(t.get("transaction_hash") or "")
    avg_px = (proceeds / shares) if shares > 0 else None
    return {
        "shares": round(shares, 6),
        "avg_price": round(avg_px, 6) if avg_px is not None else None,
        "proceeds": round(proceeds, 6),
        "fees": round(fees, 6),
        "match_time": last_ts if last_ts > 0 else None,
        "tx_hash": tx_hash,
    }


def recent_buy_trades(since_epoch=None, limit=30):
    """Return recent confirmed BUY trades by our funder for 1:1 manual-open detection."""
    client = _get_client()
    funder = _funder_lower()
    trades = client.get_trades() or []
    out = []
    for t in trades[:limit]:
        if not isinstance(t, dict):
            continue
        if str(t.get("status") or "").upper() in ("FAILED", "REJECTED"):
            continue
        mt = float(t.get("match_time") or 0)
        if since_epoch and mt and mt < float(since_epoch):
            continue
        trader_side = str(t.get("trader_side") or "").upper()
        side = str(t.get("side") or "").upper()
        maker_addr = str(t.get("maker_address") or "").strip().lower()
        if trader_side == "TAKER" and side == "BUY" and (not funder or maker_addr == funder):
            out.append({
                "asset_id": str(t.get("asset_id") or ""),
                "market": str(t.get("market") or ""),
                "outcome": str(t.get("outcome") or ""),
                "size": float(t.get("size") or 0),
                "price": float(t.get("price") or 0),
                "match_time": mt,
                "tx_hash": str(t.get("transaction_hash") or ""),
            })
            continue
        for mo in (t.get("maker_orders") or []):
            if not isinstance(mo, dict):
                continue
            if str(mo.get("side") or "").upper() != "BUY":
                continue
            if funder and str(mo.get("maker_address") or "").strip().lower() != funder:
                continue
            out.append({
                "asset_id": str(mo.get("asset_id") or t.get("asset_id") or ""),
                "market": str(t.get("market") or ""),
                "outcome": str(mo.get("outcome") or t.get("outcome") or ""),
                "size": float(mo.get("matched_amount") or 0),
                "price": float(mo.get("price") or t.get("price") or 0),
                "match_time": mt,
                "tx_hash": str(t.get("transaction_hash") or ""),
            })
    return out


def place_market_sell(conn, token_id, shares, limit_price, dry_run=False):
    """GB-98: Submit an immediate (FAK/IOC) SELL order on Polymarket CLOB to settle an open LIVE position."""
    sh = round(float(shares), 2)
    px = round(max(0.01, min(0.99, float(limit_price))), 2)
    if sh <= 0:
        return {"ok": False, "error": "shares must be > 0"}
    if dry_run:
        return {"ok": True, "dry_run": True, "shares": sh, "price": px}
    try:
        from py_clob_client_v2.clob_types import OrderArgs, OrderType
        from py_clob_client_v2.order_builder.constants import SELL
        asset = _order_asset(str(token_id))
        client = _get_client()
        signed = client.create_order(OrderArgs(**asset, price=px, size=sh, side=SELL))
        ot = getattr(OrderType, "FAK", getattr(OrderType, "FOK", OrderType.GTC))
        resp = client.post_order(signed, ot, post_only=False)
        oid = resp.get("orderID") if isinstance(resp, dict) else None
        ok = bool(resp.get("success", True)) if isinstance(resp, dict) else bool(resp)
        try:
            db.event(conn, "POLY_LIVE_SELL", "FAK SELL %s @ %.2f x %.2f sh -> %s" % (
                str(token_id)[:12], px, sh, oid))
        except Exception:
            pass
        return {"ok": ok, "order_id": oid, "price": px, "shares": sh, "response": resp}
    except Exception as e:
        return {"ok": False, "error": "Polymarket sell failed: %s" % _safe_error(e)}
