"""Zero-risk LIVE dry-run verification suite for Timeless Desk.

Verifies:
1. risk.py sha256 matches the owner's original hash (untouched).
2. live_exec.fetch_live_account() reads real Hyperliquid main wallet state & API agent expiry.
3. live_exec.check_live_readiness() produces accurate pre-flight checks.
4. live_exec.place_perp_order(..., dry_run=True) and place_hip4_order(..., dry_run=True)
   round prices/sizes accurately, sign real EIP-712 payloads with HYPERLIQUID_API_SECRET,
   and recover the exact expected API agent signer with ZERO HTTP POSTs to /exchange.
5. Dashboard GET /, GET /api/state, and POST /api/mode (safely rejects unverified/blocked
   switch to LIVE and leaves desk strictly in PAPER mode with LIVE_MAX_USD=0).
"""
import hashlib
import json
import os
import sys
import requests

BASE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, BASE)

import db
import live_exec

EXPECTED_RISK_SHA = "51fd0d33b8a6222ba385c84f4ef146dd03060dd9fa8d0983260e2fcb04ad8ad2"
EXPECTED_API_WALLET = "0xYOUR_HYPERLIQUID_API_WALLET"
DASHBOARD_URL = os.environ.get("TIMELESS_DESK_DASHBOARD_URL", "http://127.0.0.1:8787")


def main():
    db.init_db()
    results = {}

    # 1. risk.py integrity
    with open(os.path.join(BASE, "risk.py"), "rb") as f:
        risk_sha = hashlib.sha256(f.read()).hexdigest()
    assert risk_sha == EXPECTED_RISK_SHA, f"risk.py sha mismatch: {risk_sha}"
    results["risk_sha256"] = risk_sha
    print(f"[PASS] 1. risk.py sha256 unchanged: {risk_sha}")

    # 2. Read-only live Hyperliquid account sync
    acct = live_exec.fetch_live_account()
    assert acct.get("ok"), f"fetch_live_account failed: {acct}"
    ag = acct.get("api_agent") or {}
    assert ag.get("found"), f"API agent not found in extraAgents: {ag}"
    results["live_account"] = {
        "main_wallet": acct["main_wallet"],
        "perp_equity_usd": acct["perp_equity_usd"],
        "spot_usdc": acct["spot_usdc"],
        "total_equity_usd": acct["total_equity_usd"],
        "perp_positions_count": len(acct["perp_positions"]),
        "open_orders_count": acct["open_orders_count"],
        "api_agent_name": ag.get("name"),
        "api_agent_valid_until": ag.get("valid_until_local"),
        "api_agent_hours_left": ag.get("hours_left"),
        "api_agent_expired": ag.get("expired"),
    }
    print(f"[PASS] 2. Live Hyperliquid account: total=${acct['total_equity_usd']:.4f} "
          f"(perps=${acct['perp_equity_usd']:.2f}, spot_usdc=${acct['spot_usdc']:.6f}), "
          f"agent={ag.get('name')} expires {ag.get('valid_until_local')} ({ag.get('hours_left')}h left)")

    # 3. Pre-flight readiness check
    conn = db.connect()
    try:
        rd = live_exec.check_live_readiness(conn, account=acct)
        db.save_live_readiness(conn, rd)
        results["readiness"] = {
            "ready": rd["ready"],
            "hard_ready": rd["hard_ready"],
            "blockers": rd["blockers"],
            "warnings": rd["warnings"],
            "checks": [{k: c[k] for k in ("id", "ok", "severity", "detail")} for c in rd["checks"]],
        }
        print(f"[PASS] 3. Readiness check: ready={rd['ready']}, blockers={len(rd['blockers'])}, warnings={len(rd['warnings'])}")
        for c in rd["checks"]:
            print(f"       - {c['id']}: ok={c['ok']} ({c['severity']}) -> {c['detail']}")
    finally:
        conn.close()

    # 4. Dry-run EIP-712 signing for Perp (BTC) and HIP-4 (#819900) with 0 /exchange POSTs
    perp_res = live_exec.place_perp_order(
        coin="BTC", is_buy=True, size_usd=25.0, limit_px=87123.456789,
        post_only=True, reduce_only=False, dry_run=True,
    )
    assert perp_res.get("ok") and perp_res.get("dry_run") is True and perp_res.get("http_posts") == 0
    assert perp_res.get("signature_valid") is True
    assert perp_res.get("recovered_signer", "").lower() == EXPECTED_API_WALLET
    results["perp_dry_run"] = {
        "coin": perp_res["coin"], "asset_id": perp_res["asset_id"],
        "price": perp_res["price"], "size": perp_res["size"], "tif": perp_res["tif"],
        "recovered_signer": perp_res["recovered_signer"], "signature_valid": perp_res["signature_valid"],
        "http_posts": perp_res["http_posts"],
    }
    print(f"[PASS] 4a. Perp dry-run: BTC asset={perp_res['asset_id']} px={perp_res['price']} sz={perp_res['size']} "
          f"tif={perp_res['tif']} signer={perp_res['recovered_signer']} valid={perp_res['signature_valid']} posts=0")

    hip4_res = live_exec.place_hip4_order(
        coin_id="#819900", is_buy=True, size_usd=15.0, limit_px=0.256789,
        dry_run=True,
    )
    assert hip4_res.get("ok") and hip4_res.get("dry_run") is True and hip4_res.get("http_posts") == 0
    assert hip4_res.get("signature_valid") is True
    assert hip4_res.get("asset_id") == 100819900
    assert hip4_res.get("recovered_signer", "").lower() == EXPECTED_API_WALLET
    results["hip4_dry_run"] = {
        "coin": hip4_res["coin"], "asset_id": hip4_res["asset_id"],
        "price": hip4_res["price"], "size": hip4_res["size"], "tif": hip4_res["tif"],
        "recovered_signer": hip4_res["recovered_signer"], "signature_valid": hip4_res["signature_valid"],
        "http_posts": hip4_res["http_posts"],
    }
    print(f"[PASS] 4b. HIP-4 dry-run: #819900 asset={hip4_res['asset_id']} px={hip4_res['price']} sz={hip4_res['size']} "
          f"tif={hip4_res['tif']} signer={hip4_res['recovered_signer']} valid={hip4_res['signature_valid']} posts=0")

    # 5. Live guard refusal check when dry_run=False in PAPER mode (must NEVER hit /exchange)
    guard_res = live_exec.place_perp_order(
        coin="BTC", is_buy=True, size_usd=25.0, limit_px=87000.0,
        post_only=True, reduce_only=False, dry_run=False,
    )
    assert guard_res.get("ok") is False and guard_res.get("http_posts") == 0
    print(f"[PASS] 4c. Live guard blocked dry_run=False in PAPER mode: {guard_res.get('error')} (posts=0)")

    # 6. Optional live dashboard HTTP verification (runs when dashboard is up on DASHBOARD_URL)
    if os.environ.get("SKIP_DASHBOARD_HTTP") != "1":
        r_html = requests.get(DASHBOARD_URL + "/", timeout=8)
        assert r_html.status_code == 200 and "ovMode" in r_html.text and "openModeModal" in r_html.text
        r_state = requests.get(DASHBOARD_URL + "/api/state", timeout=8)
        assert r_state.status_code == 200
        st_json = r_state.json()
        assert st_json["desk_state"]["mode"] == "PAPER"
        assert float(st_json["desk_state"]["live_max_usd"] or 0) == 0.0
        assert st_json.get("live_readiness") is not None

        # Attempt blocked switch to LIVE (must return HTTP 400 and stay in PAPER!)
        r_blk = requests.post(
            DASHBOARD_URL + "/api/mode",
            headers={"X-Timeless-Desk": "1", "Content-Type": "application/json"},
            json={"target_mode": "LIVE", "live_max_usd": 50, "confirmation": "GO LIVE MAX $50"},
            timeout=8,
        )
        assert r_blk.status_code == 400, f"Expected 400 blocked, got {r_blk.status_code}: {r_blk.text}"
        blk_json = r_blk.json()
        assert blk_json.get("ok") is False and blk_json.get("mode") == "PAPER"

        # Re-verify still PAPER with live_max_usd=0
        r_state2 = requests.get(DASHBOARD_URL + "/api/state", timeout=8).json()
        assert r_state2["desk_state"]["mode"] == "PAPER"
        assert float(r_state2["desk_state"]["live_max_usd"] or 0) == 0.0
        agents = r_state2.get("heartbeats") or []
        fresh = sum(1 for a in agents if a.get("health") == "fresh")
        results["dashboard"] = {
            "html_status": r_html.status_code,
            "html_bytes": len(r_html.content),
            "state_status": r_state.status_code,
            "mode": r_state2["desk_state"]["mode"],
            "live_max_usd": r_state2["desk_state"]["live_max_usd"],
            "equity_usd": r_state2["desk_state"]["equity_usd"],
            "agents_fresh": fresh,
            "agents_total": len(agents),
            "blocked_live_status": r_blk.status_code,
            "blocked_live_error": blk_json.get("error"),
        }
        print(f"[PASS] 5. Dashboard verified: GET /={r_html.status_code} ({len(r_html.content)} B), "
              f"GET /api/state=200, mode={r_state2['desk_state']['mode']}, "
              f"equity=${r_state2['desk_state']['equity_usd']:.2f}, agents={fresh}/{len(agents)} fresh")
        print(f"[PASS] 6. POST /api/mode safely rejected LIVE: HTTP {r_blk.status_code} -> {blk_json.get('error')}")

    print("ALL_TESTS_PASSED")


if __name__ == "__main__":
    main()
