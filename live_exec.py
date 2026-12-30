"""Hyperliquid Live Production Execution Engine for Timeless Desk.

Supports BOTH Hyperliquid Perps and Hyperliquid HIP-4 Outcome markets using the
single Hyperliquid API agent wallet (HYPERLIQUID_API_SECRET trading on behalf of
HYPERLIQUID_MAIN_WALLET).

Safety guarantees:
- NEVER prints, logs, or returns HYPERLIQUID_API_SECRET.
- NEVER sends an HTTP POST to /exchange unless:
    dry_run is False AND runtime mode == "LIVE" AND live_max_usd > 0 AND kill_switch == 0.
- dry_run=True performs full precision rounding, asset resolution, and real EIP-712
  L1 action signing + local signer recovery with ZERO network POSTs to /exchange.
"""
import math
import os
import time
from datetime import datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

import requests

import db
import risk

BASE = os.path.dirname(os.path.abspath(__file__))
HL_INFO_URL = "https://api.hyperliquid.xyz/info"
HL_EXCHANGE_URL = "https://api.hyperliquid.xyz/exchange"
TZ = ZoneInfo("America/Mexico_City")

MIN_LIVE_BALANCE_USD = 10.0
MIN_PAPER_SOAK_NIGHTS = 3
MIN_PAPER_SOAK_HOURS = 72.0
EXPIRY_WARN_HOURS = 24.0
HIP4_ASSET_OFFSET = 100_000_000
HIP4_SZ_DECIMALS = 2

_PERP_META_CACHE = {"t": 0.0, "by_coin": {}}
_ABSTRACTION_CACHE = {}


def get_user_abstraction(main_wallet):
    now = time.time()
    hit = _ABSTRACTION_CACHE.get(main_wallet.lower())
    if hit and now - hit[0] < 300:
        return hit[1]
    try:
        value = _info({"type": "userAbstraction", "user": main_wallet}, timeout=8)
    except Exception:
        if hit:
            return hit[1]
        raise
    if not isinstance(value, str):
        raise ValueError("unexpected userAbstraction response")
    _ABSTRACTION_CACHE[main_wallet.lower()] = (now, value)
    return value
_SESSION = requests.Session()
_SESSION.headers.update({"User-Agent": "timeless-desk-live/1.0", "Content-Type": "application/json"})


def _load_env():
    """Read key=value pairs from .env without ever logging values."""
    env = {}
    env_path = os.path.join(BASE, ".env")
    try:
        with open(env_path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    env[k.strip()] = v.strip().strip('"').strip("'")
    except Exception:
        pass
    # Process environment overrides .env if explicitly set
    for k in ("MODE", "LIVE_MAX_USD", "HYPERLIQUID_MAIN_WALLET",
              "HYPERLIQUID_API_WALLET", "HYPERLIQUID_API_SECRET"):
        if os.environ.get(k):
            env[k] = os.environ[k].strip()
    return env


def _info(body, timeout=12):
    # GB-96: /info is read-only, so transient failures can be retried safely.
    # Never retry /exchange submissions here (duplicate-order risk).
    delays = (0.3, 0.7, 1.2)
    for attempt in range(len(delays) + 1):
        try:
            r = _SESSION.post(HL_INFO_URL, json=body, timeout=timeout)
            r.raise_for_status()
            return r.json()
        except (requests.exceptions.ConnectionError, requests.exceptions.Timeout,
                requests.exceptions.ChunkedEncodingError, requests.exceptions.HTTPError) as ex:
            if isinstance(ex, requests.exceptions.SSLError):
                raise
            if isinstance(ex, requests.exceptions.HTTPError):
                code = getattr(getattr(ex, "response", None), "status_code", None)
                if code not in (429, 500, 502, 503, 504):
                    raise
            if attempt >= len(delays):
                raise
            time.sleep(delays[attempt])


def _f(x, default=0.0):
    try:
        return float(x)
    except Exception:
        return default


def _fmt_local_epoch_ms(ms):
    try:
        dt = datetime.fromtimestamp(float(ms) / 1000.0, tz=TZ)
        return dt.strftime("%Y-%m-%d %H:%M:%S UTC-6")
    except Exception:
        return None


def _float_to_wire(val, max_decimals=8):
    """Format a float cleanly as a wire string with no trailing zeros or scientific notation."""
    d = Decimal(f"{val:.{max_decimals}f}").normalize()
    s = format(d, "f")
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return "0" if s in ("", "-0") else s


# ---------------------------------------------------------------- precision & assets
def round_price(px, sz_decimals=2, is_spot=False):
    """Hyperliquid price rounding: <= 5 significant figures and <= (8 if spot else 6) - szDecimals decimals."""
    px = float(px)
    if px <= 0:
        raise ValueError("price must be > 0")
    if is_spot:
        max_dec = max(0, 8 - int(sz_decimals))
    else:
        max_dec = max(0, 6 - int(sz_decimals))
    if px >= 100_000:
        rounded = round(px)
        return str(int(rounded))
    # 5 significant figures
    sig_dec = max(0, 5 - int(math.floor(math.log10(abs(px)))) - 1)
    dec = min(max_dec, sig_dec)
    rounded = round(px, dec)
    return _float_to_wire(rounded, max_decimals=dec)


def round_size(sz, sz_decimals=2):
    """Round order size to exact Hyperliquid szDecimals (truncating down to avoid over-sizing)."""
    sz = float(sz)
    if sz <= 0:
        raise ValueError("size must be > 0")
    dec = max(0, int(sz_decimals))
    factor = 10 ** dec
    floored = math.floor(sz * factor + 1e-12) / factor
    if floored <= 0:
        raise ValueError("size rounds to 0 at szDecimals=%d" % dec)
    return _float_to_wire(floored, max_decimals=dec)


def get_perp_meta(force=False):
    """Fetch and cache Hyperliquid perp universe: coin -> {asset_id, sz_decimals, max_leverage}."""
    now = time.time()
    if not force and _PERP_META_CACHE["by_coin"] and (now - _PERP_META_CACHE["t"] < 300):
        return _PERP_META_CACHE["by_coin"]
    meta = _info({"type": "meta"}, timeout=12)
    by_coin = {}
    for idx, item in enumerate(meta.get("universe") or []):
        name = item.get("name")
        if name:
            by_coin[name] = {
                "asset_id": idx,
                "sz_decimals": int(item.get("szDecimals", 2)),
                "max_leverage": int(item.get("maxLeverage", 1)),
            }
    _PERP_META_CACHE["t"] = now
    _PERP_META_CACHE["by_coin"] = by_coin
    return by_coin


def resolve_hip4_asset(coin_id):
    """Resolve a HIP-4 outcome coin string ('#<10*outcome+side>') to its Hyperliquid asset ID.

    Per Hyperliquid HIP-4 spec:
      encoding = 10 * outcome_id + side (0=YES, 1=NO)
      coin string for l2Book / order placement: '#<encoding>'
      balance coin in spotClearinghouseState:   '+<encoding>'
      integer asset id for /exchange orders:    100_000_000 + encoding
    """
    s = str(coin_id).strip()
    if s.startswith("#") or s.startswith("+"):
        enc = int(s[1:])
    else:
        enc = int(s)
    if enc < 0:
        raise ValueError("invalid HIP-4 encoding: %s" % coin_id)
    return {
        "asset_id": HIP4_ASSET_OFFSET + enc,
        "encoding": enc,
        "outcome_id": enc // 10,
        "side": enc % 10,
        "coin": "#%d" % enc,
        "balance_coin": "+%d" % enc,
        "sz_decimals": HIP4_SZ_DECIMALS,
    }


# ---------------------------------------------------------------- read-only account sync
def fetch_live_account(main_wallet=None, api_wallet=None):
    """Read-only sync of live Hyperliquid account state via /info."""
    env = _load_env()
    main_w = (main_wallet or env.get("HYPERLIQUID_MAIN_WALLET") or "").strip()
    api_w = (api_wallet or env.get("HYPERLIQUID_API_WALLET") or "").strip()
    if not main_w:
        return {"ok": False, "error": "HYPERLIQUID_MAIN_WALLET not configured"}

    try:
        ch = _info({"type": "clearinghouseState", "user": main_w}, timeout=12)
        sp = _info({"type": "spotClearinghouseState", "user": main_w}, timeout=12)
        oo = _info({"type": "openOrders", "user": main_w}, timeout=12)
        ea = _info({"type": "extraAgents", "user": main_w}, timeout=12)
    except Exception as e:
        return {"ok": False, "error": "Hyperliquid /info error: %s" % type(e).__name__}
    try:
        abstraction = get_user_abstraction(main_w)
    except Exception:
        abstraction = None

    ms = ch.get("marginSummary") or {}
    perp_equity = _f(ms.get("accountValue"))
    withdrawable = _f(ch.get("withdrawable"))
    margin_used = _f(ms.get("totalMarginUsed"))

    perp_positions = []
    for ap in ch.get("assetPositions") or []:
        pos = ap.get("position") or {}
        szi = _f(pos.get("szi"))
        if abs(szi) < 1e-12:
            continue
        perp_positions.append({
            "coin": pos.get("coin"),
            "side": "LONG" if szi > 0 else "SHORT",
            "szi": szi,
            "abs_szi": abs(szi),
            "entry_px": _f(pos.get("entryPx")),
            "position_value": _f(pos.get("positionValue")),
            "unrealized_pnl": _f(pos.get("unrealizedPnl")),
            "leverage": pos.get("leverage"),
        })

    spot_usdc = 0.0
    spot_usdc_hold = 0.0
    hip4_balances = []
    for b in (sp.get("balances") or []):
        coin = str(b.get("coin") or "")
        total = _f(b.get("total"))
        hold = _f(b.get("hold"))
        if coin == "USDC":
            spot_usdc = total
            spot_usdc_hold = hold
        elif coin.startswith("+") and abs(total) > 1e-9:
            hip4_balances.append({
                "coin": coin,
                "order_coin": "#" + coin[1:],
                "total": total,
                "hold": hold,
                "entry_ntl": _f(b.get("entryNtl")),
            })

    unified = abstraction == "unifiedAccount" or (
        abstraction is None and perp_equity <= 0 and spot_usdc > 0)
    if unified:
        # Unified accounts keep shared collateral, including unrealized PnL, in Spot USDC.
        # Count that pool once; do not add the perps clearinghouse value on top.
        total_equity = spot_usdc
        # Availability after maintenance margin is not the collateral free to open a new position.
        available = max(0.0, spot_usdc - spot_usdc_hold)
        available = min(available, max(0.0, total_equity - margin_used))
        for item in (sp.get("tokenToAvailableAfterMaintenance") or []):
            try:
                if int(item[0]) == 0:
                    available = min(available, max(0.0, _f(item[1])))
                    break
            except Exception:
                pass
        withdrawable = available
    else:
        total_equity = perp_equity + spot_usdc

    agent_info = {
        "configured_wallet": api_w,
        "found": False,
        "name": None,
        "valid_until_ms": None,
        "valid_until_local": None,
        "hours_left": None,
        "expired": True,
    }
    now_ms = time.time() * 1000.0
    if isinstance(ea, list) and api_w:
        for ag in ea:
            if str(ag.get("address", "")).lower() == api_w.lower():
                vu = ag.get("validUntil")
                hours_left = ((float(vu) - now_ms) / 3600000.0) if vu else None
                agent_info.update({
                    "found": True,
                    "name": ag.get("name"),
                    "valid_until_ms": vu,
                    "valid_until_local": _fmt_local_epoch_ms(vu) if vu else None,
                    "hours_left": round(hours_left, 2) if hours_left is not None else None,
                    "expired": (hours_left is None) or (hours_left <= 0),
                })
                break

    return {
        "ok": True,
        "checked_at": db.ts(),
        "checked_epoch": time.time(),
        "main_wallet": main_w,
        "perp_equity_usd": round(perp_equity, 6),
        "withdrawable_usd": round(withdrawable, 6),
        "margin_used_usd": round(margin_used, 6),
        "spot_usdc": round(spot_usdc, 6),
        "spot_usdc_hold": round(spot_usdc_hold, 6),
        "total_equity_usd": round(total_equity, 6),
        "user_abstraction": abstraction,
        "perp_positions": perp_positions,
        "hip4_balances": hip4_balances,
        "open_orders": oo if isinstance(oo, list) else [],
        "open_orders_count": len(oo) if isinstance(oo, list) else 0,
        "api_agent": agent_info,
    }


# ---------------------------------------------------------------- readiness checker
def _signing_deps_check():
    try:
        import eth_account  # noqa: F401
        import msgpack  # noqa: F401
        return True, "eth-account %s + msgpack %s" % (
            getattr(eth_account, "__version__", "ok"),
            getattr(msgpack, "__version__", "ok"),
        )
    except Exception as e:
        return False, "Missing signing dependency: %s" % type(e).__name__


def _api_secret_check(env):
    secret = (env.get("HYPERLIQUID_API_SECRET") or "").strip()
    expected = (env.get("HYPERLIQUID_API_WALLET") or "").strip()
    if not secret:
        return False, "HYPERLIQUID_API_SECRET missing from .env"
    if not expected:
        return False, "HYPERLIQUID_API_WALLET missing from .env"
    try:
        from eth_account import Account
        acct = Account.from_key(secret)
        derived = acct.address
        if derived.lower() != expected.lower():
            return False, "Derived address does not match HYPERLIQUID_API_WALLET"
        short_addr = derived[:6] + "..." + derived[-4:]
        return True, "API secret valid and matches %s" % short_addr
    except Exception as e:
        return False, "Invalid HYPERLIQUID_API_SECRET (%s)" % type(e).__name__


def _paper_soak_check(conn):
    if conn is None:
        return False, "No DB connection to measure PAPER soak", {"clean_nights": 0, "paper_trades": 0, "hours_run": 0.0}
    try:
        nights = conn.execute("SELECT COUNT(*) AS n FROM paper_nights WHERE clean=1").fetchone()["n"]
        paper_trades = conn.execute("SELECT COUNT(*) AS n FROM trades WHERE mode='PAPER' AND kind='EXIT'").fetchone()["n"]
        first_row = conn.execute("SELECT MIN(created_at) AS first_t FROM events").fetchone()
        hours_run = 0.0
        if first_row and first_row["first_t"]:
            try:
                dt = datetime.strptime(first_row["first_t"].replace(" UTC-6", "").strip(), "%Y-%m-%d %H:%M:%S").replace(tzinfo=TZ)
                hours_run = max(0.0, (db.now_local() - dt).total_seconds() / 3600.0)
            except Exception:
                pass
        ok = (nights >= MIN_PAPER_SOAK_NIGHTS) or (hours_run >= MIN_PAPER_SOAK_HOURS and paper_trades >= 20)
        detail = "%d/%d clean nights, %d closed PAPER trades, %.1fh run" % (
            nights, MIN_PAPER_SOAK_NIGHTS, paper_trades, hours_run
        )
        return ok, detail, {"clean_nights": nights, "paper_trades": paper_trades, "hours_run": round(hours_run, 1)}
    except Exception as e:
        return False, "PAPER soak check error: %s" % type(e).__name__, {"clean_nights": 0, "paper_trades": 0, "hours_run": 0.0}


def check_live_readiness(conn=None, requested_budget_usd=None, account=None):
    """Run full pre-flight readiness checks for LIVE Hyperliquid trading.

    Returns:
      {
        "ready": bool,         # True if ALL hard checks pass (and budget > 0)
        "hard_ready": bool,    # True if all non-budget hard checks pass
        "checked_at": str,
        "checked_epoch": float,
        "checks": [{id, label, ok, detail, severity, hard}],
        "blockers": [str],
        "warnings": [str],
        "account_summary": {...},
      }
    """
    env = _load_env()
    own_conn = False
    if conn is None:
        try:
            conn = db.connect()
            own_conn = True
        except Exception:
            conn = None

    try:
        st = db.state(conn) if conn is not None else None
        acct = account if account is not None else fetch_live_account()

        checks = []
        blockers = []
        warnings = []

        # 1. Signing dependencies
        deps_ok, deps_detail = _signing_deps_check()
        checks.append({
            "id": "signing_deps", "label": "EIP-712 Signing Libraries",
            "ok": deps_ok, "detail": deps_detail,
            "severity": "ok" if deps_ok else "error", "hard": True,
        })
        if not deps_ok:
            blockers.append(deps_detail)

        # 2. API secret matches API wallet
        sec_ok, sec_detail = _api_secret_check(env)
        checks.append({
            "id": "api_secret", "label": "API Agent Key Match",
            "ok": sec_ok, "detail": sec_detail,
            "severity": "ok" if sec_ok else "error", "hard": True,
        })
        if not sec_ok:
            blockers.append(sec_detail)

        # 3. API agent registered & not expired on Hyperliquid
        ag = (acct.get("api_agent") or {}) if acct.get("ok") else {}
        if not acct.get("ok"):
            ag_ok, ag_sev, ag_detail = False, "error", acct.get("error") or "Unable to query Hyperliquid extraAgents"
        elif not ag.get("found"):
            ag_ok, ag_sev, ag_detail = False, "error", "API wallet not found in Hyperliquid extraAgents"
        elif ag.get("expired"):
            ag_ok, ag_sev, ag_detail = False, "error", "API wallet expired (%s)" % (ag.get("valid_until_local") or "unknown")
        else:
            hrs = ag.get("hours_left") or 0.0
            ag_ok = True
            ag_sev = "warn" if hrs < EXPIRY_WARN_HOURS else "ok"
            ag_detail = "%s active until %s (%.1fh left)" % (
                ag.get("name") or "agent", ag.get("valid_until_local") or "?", hrs
            )
            if hrs < EXPIRY_WARN_HOURS:
                warnings.append("API wallet expires in %.1fh (%s) — renew soon" % (hrs, ag.get("valid_until_local")))
        checks.append({
            "id": "api_agent", "label": "Hyperliquid API Agent",
            "ok": ag_ok, "detail": ag_detail, "severity": ag_sev, "hard": True,
        })
        if not ag_ok:
            blockers.append(ag_detail)

        # 4. Kill switch clear
        ks_tripped = bool(st["kill_switch"]) if st is not None else False
        ks_ok = not ks_tripped
        ks_detail = "Kill switch clear (OFF)" if ks_ok else ("Kill switch ACTIVE: %s" % (st["kill_reason"] or "tripped"))
        checks.append({
            "id": "kill_switch", "label": "Kill Switch",
            "ok": ks_ok, "detail": ks_detail,
            "severity": "ok" if ks_ok else "error", "hard": True,
        })
        if not ks_ok:
            blockers.append(ks_detail)

        # 5. Live budget
        if requested_budget_usd is not None:
            budget = _f(requested_budget_usd, 0.0)
        elif st is not None:
            budget = _f(st["live_max_usd"], 0.0)
        else:
            budget = _f(env.get("LIVE_MAX_USD"), 0.0)
        bud_ok = budget > 0.0
        bud_detail = ("Live budget cap set to $%.2f" % budget) if bud_ok else "LIVE_MAX_USD is $0 (set budget > $0 when arming LIVE)"
        checks.append({
            "id": "live_budget", "label": "Live Budget Cap",
            "ok": bud_ok, "detail": bud_detail,
            "severity": "ok" if bud_ok else "warn", "hard": True,
        })
        if not bud_ok:
            blockers.append(bud_detail)

        # 6. Wallet balance >= $10
        if not acct.get("ok"):
            bal_ok, bal_detail = False, acct.get("error") or "Cannot read live Hyperliquid balance"
        else:
            tot = _f(acct.get("total_equity_usd"))
            bal_ok = tot >= MIN_LIVE_BALANCE_USD
            bal_detail = "Live equity $%.2f (Perps $%.2f + Spot USDC $%.2f)%s" % (
                tot, _f(acct.get("perp_equity_usd")), _f(acct.get("spot_usdc")),
                "" if bal_ok else (" — need >= $%.0f to arm LIVE" % MIN_LIVE_BALANCE_USD),
            )
            if acct.get("user_abstraction") == "unifiedAccount":
                bal_detail = "Live equity $%.2f (Unified Account, shared Spot USDC; available $%.2f)%s" % (
                    tot, _f(acct.get("withdrawable_usd")),
                    "" if bal_ok else (" — need >= $%.0f to arm LIVE" % MIN_LIVE_BALANCE_USD),
                )
        checks.append({
            "id": "wallet_balance", "label": "Hyperliquid Live Balance",
            "ok": bal_ok, "detail": bal_detail,
            "severity": "ok" if bal_ok else "error", "hard": True,
        })
        if not bal_ok:
            blockers.append(bal_detail)

        # 7. PAPER soak progress (advisory warning, does not hard-block if user explicitly arms)
        soak_ok, soak_detail, soak_meta = _paper_soak_check(conn)
        checks.append({
            "id": "paper_soak", "label": "PAPER Test Soak (Rec. 3+ Nights)",
            "ok": soak_ok, "detail": soak_detail,
            "severity": "ok" if soak_ok else "warn", "hard": False,
        })
        if not soak_ok:
            warnings.append("PAPER soak below recommendation (%s)" % soak_detail)

        hard_non_budget_ok = all(c["ok"] for c in checks if c["hard"] and c["id"] != "live_budget")
        ready = all(c["ok"] for c in checks if c["hard"])

        account_summary = {
            "ok": bool(acct.get("ok")),
            "main_wallet": acct.get("main_wallet"),
            "perp_equity_usd": acct.get("perp_equity_usd", 0.0),
            "withdrawable_usd": acct.get("withdrawable_usd", 0.0),
            "spot_usdc": acct.get("spot_usdc", 0.0),
            "total_equity_usd": acct.get("total_equity_usd", 0.0),
            "user_abstraction": acct.get("user_abstraction"),
            "perp_positions_count": len(acct.get("perp_positions") or []),
            "perp_positions": acct.get("perp_positions") or [],
            "hip4_balances_count": len(acct.get("hip4_balances") or []),
            "open_orders_count": acct.get("open_orders_count", 0),
            "api_agent": ag,
            "paper_soak": soak_meta,
        }

        return {
            "ready": ready,
            "hard_ready": hard_non_budget_ok,
            "checked_at": db.ts(),
            "checked_epoch": time.time(),
            "checks": checks,
            "blockers": blockers,
            "warnings": warnings,
            "account_summary": account_summary,
        }
    finally:
        if own_conn and conn is not None:
            conn.close()


# ---------------------------------------------------------------- EIP-712 L1 signing
def build_and_sign_action(action, nonce=None, vault_address=None, is_mainnet=True):
    """Build and sign a Hyperliquid L1 Action using official EIP-712 signing.

    Returns a dict with the signed wire payload plus local signer verification.
    Never exposes HYPERLIQUID_API_SECRET.
    """
    import msgpack
    from eth_account import Account
    from eth_account.messages import encode_typed_data
    from eth_utils import keccak

    env = _load_env()
    secret = (env.get("HYPERLIQUID_API_SECRET") or "").strip()
    expected = (env.get("HYPERLIQUID_API_WALLET") or "").strip()
    if not secret:
        raise RuntimeError("HYPERLIQUID_API_SECRET not configured")

    acct = Account.from_key(secret)
    nonce = int(time.time() * 1000) if nonce is None else int(nonce)

    data = msgpack.packb(action) + nonce.to_bytes(8, "big")
    if vault_address is None:
        data += b"\x00"
    else:
        v = vault_address[2:] if vault_address.startswith("0x") else vault_address
        data += b"\x01" + bytes.fromhex(v)
    connection_id = keccak(data)

    typed_data = {
        "domain": {
            "chainId": 1337,
            "name": "Exchange",
            "verifyingContract": "0x0000000000000000000000000000000000000000",
            "version": "1",
        },
        "types": {
            "Agent": [
                {"name": "source", "type": "string"},
                {"name": "connectionId", "type": "bytes32"},
            ],
            "EIP712Domain": [
                {"name": "name", "type": "string"},
                {"name": "version", "type": "string"},
                {"name": "chainId", "type": "uint256"},
                {"name": "verifyingContract", "type": "address"},
            ],
        },
        "primaryType": "Agent",
        "message": {
            "source": "a" if is_mainnet else "b",
            "connectionId": connection_id,
        },
    }
    signable = encode_typed_data(full_message=typed_data)
    signed = acct.sign_message(signable)
    recovered = Account.recover_message(signable, signature=signed.signature)
    sig_dict = {
        "r": hex(signed.r),
        "s": hex(signed.s),
        "v": int(signed.v),
    }
    wire = {
        "action": action,
        "nonce": nonce,
        "signature": sig_dict,
    }
    if vault_address is not None:
        wire["vaultAddress"] = vault_address

    sig_valid = recovered.lower() == acct.address.lower()
    if expected:
        sig_valid = sig_valid and (recovered.lower() == expected.lower())

    return {
        "wire": wire,
        "action": action,
        "nonce": nonce,
        "connection_id": "0x" + connection_id.hex(),
        "recovered_signer": recovered,
        "expected_signer": expected or acct.address,
        "signature_valid": sig_valid,
    }


# ---------------------------------------------------------------- guarded order execution
def _check_live_guard(conn=None, dry_run=False):
    if dry_run:
        return True, "dry_run"
    own = False
    if conn is None:
        conn = db.connect()
        own = True
    try:
        st = db.state(conn)
        if st["kill_switch"]:
            return False, "kill switch is ACTIVE"
        if (st["mode"] or "PAPER").upper() != "LIVE":
            return False, "runtime mode is %s (not LIVE)" % st["mode"]
        if _f(st["live_max_usd"]) <= 0.0:
            return False, "live_max_usd <= 0"
        return True, "ok"
    finally:
        if own:
            conn.close()


DEFAULT_LIVE_PERP_LEVERAGE = 3
_LEVERAGE_SET = {}  # coin -> leverage already set this process


def live_perp_leverage():
    """Target LIVE Hyperliquid Perps leverage (clamped 1..5, default 3x cross)."""
    env = _load_env()
    raw = os.environ.get("LIVE_PERP_LEVERAGE") or env.get("LIVE_PERP_LEVERAGE") or str(DEFAULT_LIVE_PERP_LEVERAGE)
    try:
        lev = int(float(raw))
    except Exception:
        lev = DEFAULT_LIVE_PERP_LEVERAGE
    return max(1, min(5, lev))


def set_perp_leverage(coin, leverage, is_cross=True, dry_run=False, conn=None):
    """Set Hyperliquid perp leverage via updateLeverage L1 action (cached per coin)."""
    meta = get_perp_meta()
    info = meta.get(coin)
    if not info:
        return {"ok": False, "error": "Unknown coin: %s" % coin}
    lev = max(1, min(int(leverage), int(info.get("max_leverage") or 1)))
    if not dry_run and _LEVERAGE_SET.get(coin) == (lev, bool(is_cross)):
        return {"ok": True, "cached": True, "coin": coin, "leverage": lev}
    action = {
        "type": "updateLeverage",
        "asset": int(info["asset_id"]),
        "isCross": bool(is_cross),
        "leverage": int(lev),
    }
    signed = build_and_sign_action(action)
    res = _submit_signed(signed, dry_run=dry_run, conn=conn, emergency_close=False)
    if res.get("ok") and not dry_run:
        _LEVERAGE_SET[coin] = (lev, bool(is_cross))
    res["leverage"] = lev
    return res


def _cap_size_usd(size_usd, live_max_usd=None, real_equity=None, market_mode="CALM", leverage=1):
    size = float(size_usd)
    lev = max(1.0, float(leverage or 1.0))
    if real_equity is not None and live_max_usd is not None:
        eff = min(float(real_equity), float(live_max_usd))
        cap = eff * risk.max_fraction_for_mode(market_mode) * lev
        size = min(size, cap)
    elif live_max_usd is not None:
        size = min(size, float(live_max_usd) * risk.max_fraction_for_mode(market_mode) * lev)
    return max(0.0, size)


def _submit_signed(signed_pkg, dry_run=False, conn=None, emergency_close=False):
    """Submit a signed L1 action to /exchange ONLY when dry_run=False and live guard passes
    (or emergency_close=True for kill-switch cancels and reduce-only closes)."""
    if dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "http_posts": 0,
            "action": signed_pkg["action"],
            "nonce": signed_pkg["nonce"],
            "recovered_signer": signed_pkg["recovered_signer"],
            "expected_signer": signed_pkg["expected_signer"],
            "signature_valid": signed_pkg["signature_valid"],
        }
    if not emergency_close:
        ok, reason = _check_live_guard(conn=conn, dry_run=False)
        if not ok:
            return {"ok": False, "dry_run": False, "http_posts": 0, "error": "LIVE guard blocked: %s" % reason}
        action = signed_pkg.get("action") or {}
        if action.get("type") == "order":
            orders = action.get("orders") or []
            is_entry = any(
                (not o.get("r")) if int(o.get("a", 0)) < HIP4_ASSET_OFFSET else bool(o.get("b"))
                for o in orders)
            if is_entry:
                own = conn is None
                c = db.connect() if own else conn
                try:
                    if db.is_entries_paused(c, "LIVE"):
                        return {"ok": False, "dry_run": False, "http_posts": 0,
                                "error": "LIVE guard blocked: LIVE entries paused"}
                finally:
                    if own:
                        c.close()
    if not signed_pkg.get("signature_valid"):
        return {"ok": False, "dry_run": False, "http_posts": 0, "error": "Local EIP-712 signer mismatch"}

    try:
        r = _SESSION.post(HL_EXCHANGE_URL, json=signed_pkg["wire"], timeout=12)
        r.raise_for_status()
        resp = r.json()
        return {"ok": resp.get("status") == "ok", "dry_run": False, "http_posts": 1, "response": resp}
    except Exception as e:
        return {"ok": False, "dry_run": False, "http_posts": 1, "error": "Exchange POST failed: %s" % type(e).__name__}


def place_perp_order(coin, is_buy, size_usd, limit_px, post_only=True, reduce_only=False,
                     dry_run=False, conn=None, live_max_usd=None, real_equity=None, market_mode="CALM",
                     emergency_close=False, close_qty=None, leverage=1):
    """Place (or dry-run sign) a Hyperliquid Perp order."""
    meta = get_perp_meta()
    info = meta.get(coin)
    if not info:
        return {"ok": False, "error": "Unknown Hyperliquid perp coin: %s" % coin}

    eff_lev = max(1, min(int(leverage or 1), int(info.get("max_leverage") or 1)))
    if not reduce_only and not dry_run and eff_lev >= 1:
        try:
            set_perp_leverage(coin, eff_lev, is_cross=True, dry_run=False, conn=conn)
        except Exception:
            pass

    eff_size_usd = float(size_usd)
    if not reduce_only:
        eff_size_usd = _cap_size_usd(eff_size_usd, live_max_usd=live_max_usd,
                                     real_equity=real_equity, market_mode=market_mode, leverage=eff_lev)
    if not reduce_only and (conn is not None or not dry_run):
        own_cap = conn is None
        cap_conn = None
        try:
            cap_conn = db.connect() if own_cap else conn
            user_cap = db.perp_position_cap(cap_conn)
            if user_cap is not None:
                runtime = db.get_runtime_mode(cap_conn)
                limits = [user_cap]
                if runtime["mode"] == "LIVE":
                    limits.append(float(runtime["live_max_usd"]))
                    limits.append(float(runtime["live_max_usd"]) * risk.max_fraction_for_mode(market_mode))
                if live_max_usd is not None:
                    limits.append(float(live_max_usd))
                    limits.append(float(live_max_usd) * risk.max_fraction_for_mode(market_mode))
                if real_equity is not None:
                    limits.append(float(real_equity) * risk.max_fraction_for_mode(market_mode))
                eff_size_usd = min(eff_size_usd, max(0.0, min(limits)) * eff_lev)
        except Exception as e:
            return {"ok": False, "error": "Hyperliquid per-position cap unavailable: %s" % type(e).__name__}
        finally:
            if own_cap and cap_conn is not None:
                cap_conn.close()
    if eff_size_usd <= 0:
        return {"ok": False, "error": "Order size_usd <= 0 after caps"}

    px_str = round_price(limit_px, sz_decimals=info["sz_decimals"], is_spot=False)
    px_val = float(px_str)
    qty = float(close_qty) if (reduce_only and close_qty is not None) else eff_size_usd / px_val
    sz_str = round_size(qty, sz_decimals=info["sz_decimals"])
    tif = "Alo" if (post_only and not reduce_only) else "Ioc"

    order = {
        "a": info["asset_id"],
        "b": bool(is_buy),
        "p": px_str,
        "s": sz_str,
        "r": bool(reduce_only),
        "t": {"limit": {"tif": tif}},
    }
    action = {"type": "order", "orders": [order], "grouping": "na"}
    signed = build_and_sign_action(action)
    res = _submit_signed(signed, dry_run=dry_run, conn=conn, emergency_close=(emergency_close and bool(reduce_only)))
    res.update({
        "coin": coin,
        "asset_id": info["asset_id"],
        "sz_decimals": info["sz_decimals"],
        "price": px_str,
        "size": sz_str,
        "size_usd": round(float(sz_str) * px_val, 4),
        "tif": tif,
        "reduce_only": bool(reduce_only),
    })
    return res


def place_hip4_order(coin_id, is_buy, size_usd, limit_px, post_only=False,
                     dry_run=False, conn=None, live_max_usd=None, real_equity=None, market_mode="CALM"):
    """Place (or dry-run sign) a Hyperliquid HIP-4 Outcome order."""
    asset = resolve_hip4_asset(coin_id)
    eff_size_usd = float(size_usd)
    if is_buy:
        eff_size_usd = _cap_size_usd(eff_size_usd, live_max_usd=live_max_usd,
                                     real_equity=real_equity, market_mode=market_mode)
    if eff_size_usd <= 0:
        return {"ok": False, "error": "HIP-4 size_usd <= 0 after caps"}

    clamped_px = max(0.001, min(0.999, float(limit_px)))
    px_str = round_price(clamped_px, sz_decimals=asset["sz_decimals"], is_spot=True)
    px_val = float(px_str)
    sz_str = round_size(eff_size_usd / px_val, sz_decimals=asset["sz_decimals"])
    tif = "Alo" if post_only else "Ioc"

    order = {
        "a": asset["asset_id"],
        "b": bool(is_buy),
        "p": px_str,
        "s": sz_str,
        "r": False,
        "t": {"limit": {"tif": tif}},
    }
    action = {"type": "order", "orders": [order], "grouping": "na"}
    signed = build_and_sign_action(action)
    res = _submit_signed(signed, dry_run=dry_run, conn=conn)
    res.update({
        "coin": asset["coin"],
        "asset_id": asset["asset_id"],
        "sz_decimals": asset["sz_decimals"],
        "price": px_str,
        "size": sz_str,
        "size_usd": round(float(sz_str) * px_val, 4),
        "tif": tif,
    })
    return res


def cancel_all_live_orders(dry_run=False, conn=None, emergency_close=False):
    """Cancel all open Hyperliquid orders (Perps + HIP-4) for HYPERLIQUID_MAIN_WALLET."""
    acct = fetch_live_account()
    if not acct.get("ok"):
        return {"ok": False, "cancelled": 0, "error": acct.get("error")}
    orders = acct.get("open_orders") or []
    if not orders:
        return {"ok": True, "dry_run": dry_run, "cancelled": 0, "http_posts": 0}

    perp_meta = get_perp_meta()
    cancels = []
    for o in orders:
        coin = str(o.get("coin") or "")
        oid = o.get("oid")
        if oid is None:
            continue
        if coin.startswith("#"):
            aid = resolve_hip4_asset(coin)["asset_id"]
        elif coin in perp_meta:
            aid = perp_meta[coin]["asset_id"]
        else:
            continue
        cancels.append({"a": aid, "o": int(oid)})

    if not cancels:
        return {"ok": True, "dry_run": dry_run, "cancelled": 0, "http_posts": 0}

    action = {"type": "cancel", "cancels": cancels}
    signed = build_and_sign_action(action)
    res = _submit_signed(signed, dry_run=dry_run, conn=conn, emergency_close=emergency_close)
    res["cancelled"] = len(cancels)
    return res


def order_status(res):
    """Return the first Hyperliquid order status dict, or {}."""
    try:
        sts = (((res.get("response") or {}).get("response") or {}).get("data") or {}).get("statuses") or []
        return sts[0] if sts and isinstance(sts[0], dict) else {}
    except Exception:
        return {}


def cancel_perp_order(coin, oid, conn=None):
    meta = get_perp_meta()
    action = {"type": "cancel", "cancels": [{"a": meta[coin]["asset_id"], "o": int(oid)}]}
    return _submit_signed(build_and_sign_action(action), dry_run=False, conn=conn, emergency_close=True)


def fetch_recent_fills(limit=50):
    """Read-only recent Hyperliquid fills for HYPERLIQUID_MAIN_WALLET."""
    env = _load_env()
    wallet = (env.get("HYPERLIQUID_MAIN_WALLET") or "").strip()
    if not wallet:
        return []
    data = _info({"type": "userFills", "user": wallet}, timeout=10)
    if not isinstance(data, list):
        return []
    return data[:limit]


def perp_order_fill(oid):
    """Read an order's cumulative filled quantity and price from Hyperliquid.
    Handles transient unknownOid races via brief retry + openOrders/userFills fallback
    instead of throwing RuntimeError."""
    env = _load_env()
    wallet = (env.get("HYPERLIQUID_MAIN_WALLET") or "").strip()
    oid_int = int(oid)
    for delay in (0.0, 0.25, 0.5):
        if delay > 0:
            time.sleep(delay)
        data = _info({"type": "orderStatus", "user": wallet, "oid": oid_int}, timeout=8) or {}
        outer = data.get("order") or {}
        order = outer.get("order") or {}
        if data.get("status") == "order" and order:
            filled = max(0.0, _f(order.get("origSz")) - _f(order.get("sz")))
            return {"status": str(outer.get("status") or ""), "filled": filled,
                    "price": _f(order.get("limitPx"))}
    # Fallback: check openOrders + userFills so a pruned/canceled oid does not raise RuntimeError
    oo = _info({"type": "openOrders", "user": wallet}, timeout=8) or []
    if isinstance(oo, list):
        for o in oo:
            if int(o.get("oid") or -1) == oid_int:
                orig = _f(o.get("origSz"), _f(o.get("sz")))
                rem = _f(o.get("sz"))
                return {"status": "open", "filled": max(0.0, orig - rem), "price": _f(o.get("limitPx"))}
    fills = fetch_recent_fills(limit=60)
    qty = 0.0
    notional = 0.0
    for f in fills:
        if int(f.get("oid") or -1) == oid_int:
            sz = abs(_f(f.get("sz")))
            px = _f(f.get("px"))
            qty += sz
            notional += sz * px
    if qty > 0:
        return {"status": "filled", "filled": qty, "price": notional / qty}
    return {"status": "canceled", "filled": 0.0, "price": 0.0}


def flatten_all_live_positions(dry_run=False, conn=None, emergency_close=False):
    """Emergency flatten: cancel all open orders + submit reduce-only Ioc closes (1% slippage bound) for all live perps."""
    cancel_res = cancel_all_live_orders(dry_run=dry_run, conn=conn, emergency_close=emergency_close)
    acct = fetch_live_account()
    if not acct.get("ok"):
        return {"ok": False, "cancel": cancel_res, "closed": [], "error": acct.get("error")}

    positions = acct.get("perp_positions") or []
    if not positions:
        return {"ok": True, "dry_run": dry_run, "cancel": cancel_res, "closed": []}

    mids = {}
    try:
        mids = _info({"type": "allMids"}, timeout=8) or {}
    except Exception:
        pass

    closed = []
    for pos in positions:
        coin = pos["coin"]
        is_long = pos["side"] == "LONG"
        mid = _f(mids.get(coin), pos["entry_px"])
        if mid <= 0:
            continue
        # Bounded 1% slippage close
        limit_px = mid * (0.99 if is_long else 1.01)
        size_usd = pos["abs_szi"] * mid
        r = place_perp_order(
            coin=coin,
            is_buy=(not is_long),
            size_usd=size_usd,
            limit_px=limit_px,
            post_only=False,
            reduce_only=True,
            dry_run=dry_run,
            conn=conn,
            emergency_close=emergency_close,
            close_qty=pos["abs_szi"],
        )
        closed.append({"coin": coin, "side": pos["side"], "result": r})

    return {"ok": True, "dry_run": dry_run, "cancel": cancel_res, "closed": closed}
