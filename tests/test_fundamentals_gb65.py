"""GB-65 unit tests: Macro Event Calendar Guard, Live Crypto News Shock Feed,
Perps & Polymarket entry protection, and Dashboard [4] INTEL + Guardrails integration."""
import json
import os
import sys
import time
from datetime import datetime, timezone
from unittest import mock

import pytest

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

import db
import fundamentals
import desk
import prediction
import prediction_poly
import dashboard


def _init_temp_db(tmp_path, monkeypatch):
    db_path = str(tmp_path / "test_gb65.sqlite")
    monkeypatch.setenv("TIMELESS_DESK_DB", db_path)
    monkeypatch.setattr(db, "DB_PATH", db_path)
    db.init_db(db_path)
    conn = db.connect(db_path)
    prediction.ensure_tables(conn)
    prediction_poly.ensure_tables(conn)
    conn.execute(
        "UPDATE desk_state SET equity_usd=1300, mode='PAPER', live_max_usd=0, kill_switch=0,"
        " market_mode='CALM', pause_until=NULL WHERE id=1"
    )
    conn.commit()
    return conn


# ------------------------------------------------------------------ 1. Macro Calendar
def test_macro_calendar_valid_and_sorted():
    assert len(fundamentals.MACRO_EVENTS) >= 30
    types_seen = set()
    prev_ts = None
    for ev in fundamentals.MACRO_EVENTS:
        assert ev["utc"].endswith("Z")
        dt = datetime.fromisoformat(ev["utc"].replace("Z", "+00:00"))
        assert dt.tzinfo == timezone.utc
        ts = dt.timestamp()
        if prev_ts is not None:
            assert ts >= prev_ts, f"Unsorted macro event: {ev}"
        prev_ts = ts
        types_seen.add(ev["event_type"])
        assert ev["impact"] == "HIGH"
        assert ev["title"]
    assert {"FOMC", "CPI", "NFP"}.issubset(types_seen)


def test_macro_guard_window_trigger_and_clear(monkeypatch):
    monkeypatch.setenv("FUNDAMENTALS_MACRO_GUARD", "1")
    monkeypatch.setenv("MACRO_GUARD_PRE_MIN", "15")
    monkeypatch.setenv("MACRO_GUARD_POST_MIN", "15")
    # US CPI (Dec 2026 data): 2027-01-13T13:30:00Z
    ev_ts = datetime(2027, 1, 13, 13, 30, 0, tzinfo=timezone.utc).timestamp()

    # 16 min before -> clear
    r_before = fundamentals.check_macro_guard(now_ts=ev_ts - 16 * 60)
    assert r_before["active"] is False
    assert r_before["next_events"][0]["event_type"] == "CPI"

    # 10 min before -> active blackout
    r_pre = fundamentals.check_macro_guard(now_ts=ev_ts - 10 * 60)
    assert r_pre["active"] is True
    assert r_pre["event"]["event_type"] == "CPI"
    assert "Macro blackout" in r_pre["reason"]

    # Exact release time -> active blackout
    r_exact = fundamentals.check_macro_guard(now_ts=ev_ts)
    assert r_exact["active"] is True

    # 14 min after -> active blackout
    r_post = fundamentals.check_macro_guard(now_ts=ev_ts + 14 * 60)
    assert r_post["active"] is True

    # 16 min after -> clear
    r_after = fundamentals.check_macro_guard(now_ts=ev_ts + 16 * 60)
    assert r_after["active"] is False

    # Disabled via env -> clear even at exact release time
    monkeypatch.setenv("FUNDAMENTALS_MACRO_GUARD", "0")
    r_off = fundamentals.check_macro_guard(now_ts=ev_ts)
    assert r_off["active"] is False
    assert r_off["enabled"] is False


# ------------------------------------------------------------------ 2. RSS Parser, Tagging & Shock Detection
SAMPLE_RSS = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><title>Crypto News</title>
  <item>
    <title>Solana network halt freezes block production for 20 minutes</title>
    <link>https://example.com/sol-halt</link>
    <pubDate>Fri, 25 Dec 2026 21:30:00 GMT</pubDate>
  </item>
  <item>
    <title>Bitcoin rallies 3% as traders eye year-end ETF inflows</title>
    <link>https://example.com/btc-rally</link>
    <pubDate>Fri, 25 Dec 2026 21:35:00 GMT</pubDate>
  </item>
  <item>
    <title>Major exchange hack drains $120M in hot wallet funds</title>
    <link>https://example.com/ex-hack</link>
    <pubDate>Fri, 25 Dec 2026 20:00:00 GMT</pubDate>
  </item>
</channel></rss>
"""


def test_rss_parser_coin_tagging_and_shock_detection():
    now_ts = datetime(2026, 12, 25, 21, 40, 0, tzinfo=timezone.utc).timestamp()
    items = fundamentals.parse_rss_xml(SAMPLE_RSS, "TestFeed", now_ts=now_ts)
    assert len(items) == 3

    sol_item = items[0]
    assert "SOL" in sol_item["coins"]
    assert sol_item["is_shock"] is True
    assert sol_item["shock_scope"] == "COIN"
    assert sol_item["shock_term"] == "network halt"

    btc_item = items[1]
    assert "BTC" in btc_item["coins"]
    assert btc_item["is_shock"] is False

    hack_item = items[2]
    assert hack_item["coins"] == ["MARKET"]
    assert hack_item["is_shock"] is True
    assert hack_item["shock_scope"] == "MARKET"
    assert hack_item["shock_term"] == "exchange hack"


def test_news_shock_freshness_and_coin_scoping(monkeypatch):
    monkeypatch.setenv("FUNDAMENTALS_NEWS_GUARD", "1")
    monkeypatch.setenv("NEWS_SHOCK_WINDOW_MIN", "45")
    now_ts = datetime(2026, 12, 25, 21, 40, 0, tzinfo=timezone.utc).timestamp()
    items = fundamentals.parse_rss_xml(SAMPLE_RSS, "TestFeed", now_ts=now_ts)

    # SOL shock is 10m old -> blocks SOL, does NOT block BTC (exchange hack is 100m old -> expired)
    g_sol = fundamentals.check_entry_guard("SOL", now_ts=now_ts, headlines=items)
    assert g_sol["blocked"] is True
    assert g_sol["kind"] == "NEWS_SHOCK"
    assert "network halt" in g_sol["reason"]

    g_btc = fundamentals.check_entry_guard("BTC", now_ts=now_ts, headlines=items)
    assert g_btc["blocked"] is False

    # 60 minutes later, SOL shock is 70m old -> expired (>45m) -> clear
    g_sol_later = fundamentals.check_entry_guard("SOL", now_ts=now_ts + 60 * 60, headlines=items)
    assert g_sol_later["blocked"] is False

    # Market-wide shock within 45m blocks ALL coins (including poly symbol format)
    fresh_market = [dict(items[2], published_ts=now_ts - 5 * 60)]
    g_poly = fundamentals.check_entry_guard("poly-eth-15m-up", now_ts=now_ts, headlines=fresh_market)
    assert g_poly["blocked"] is True
    assert g_poly["kind"] == "NEWS_SHOCK"


def test_fail_open_on_network_and_xml_errors(tmp_path, monkeypatch):
    monkeypatch.setenv("TIMELESS_FUNDAMENTALS_CACHE", str(tmp_path / "cache.json"))
    monkeypatch.setattr(fundamentals, "_MEM_CACHE", None)

    def _boom(*args, **kwargs):
        raise OSError("network unreachable")

    monkeypatch.setattr(fundamentals.urllib.request, "urlopen", _boom)
    res = fundamentals.refresh_news_cache(force=True)
    assert res["feeds_ok"] == []
    assert len(res["feeds_failed"]) == len(fundamentals.RSS_FEEDS)
    assert res["headlines"] == []

    # Malformed XML also fails open cleanly
    class _BadResp:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self): return b"<rss><broken"

    monkeypatch.setattr(fundamentals.urllib.request, "urlopen", lambda *a, **kw: _BadResp())
    res2 = fundamentals.refresh_news_cache(force=True)
    assert res2["feeds_ok"] == []

    # Entry guard still returns blocked=False (fail-open)
    g = fundamentals.check_entry_guard("BTC", now_ts=datetime(2026, 12, 25, 18, 0, tzinfo=timezone.utc).timestamp())
    assert g["blocked"] is False

    # Even if check_macro_guard raises unexpectedly, check_entry_guard fails open
    monkeypatch.setattr(fundamentals, "check_macro_guard", lambda **kw: (_ for _ in ()).throw(RuntimeError("boom")))
    g2 = fundamentals.check_entry_guard("BTC")
    assert g2["blocked"] is False


# ------------------------------------------------------------------ 3. Perps Entry Guard (desk.py)
def _run_brain_perps(conn, monkeypatch, guard_return):
    brain = desk.Brain.__new__(desk.Brain)
    brain.conn = conn
    brain.pending = {}
    monkeypatch.setattr(desk.market, "hl_funding", lambda s: 0.0)
    monkeypatch.setattr(desk.market, "btc_trend_pct", lambda *a, **k: {"r4_pct": 0.0})
    monkeypatch.setattr(desk.market, "donchian_signal_1h", lambda *a, **k: "ABSTAIN")
    monkeypatch.setattr(desk.market, "range_7d_pct", lambda *a, **k: 10.0)
    monkeypatch.setattr(desk.market, "oi_flow_state", lambda *a, **k: {"block_long": False})
    monkeypatch.setattr(desk.market, "atr_pct_1h", lambda *a, **k: 0.01)
    monkeypatch.setattr(desk, "btc_regime_blocks_entry", lambda *a, **k: (False, ""))
    monkeypatch.setattr(desk.macro_calendar, "in_macro_blackout", lambda *a, **k: (False, None))
    monkeypatch.setattr(desk, "intel", None)
    monkeypatch.setattr(desk, "perps_poly_1h_veto", lambda *a, **kw: (False, None, {}))
    monkeypatch.setattr(desk.fundamentals, "check_entry_guard", lambda sym: guard_return)
    d = {"vault": {"verdict": "PASS", "reasons": [], "funding": 0.0}, "flag": {"direction": "LONG"}}
    tally = {"side": "LONG", "p": 0.9, "long": 5, "short": 0, "active": 5, "abstain": 3, "reason": ""}
    monkeypatch.setattr(desk, "perps_vote_tally", lambda *a, **k: tally)
    brain.perps("BTC", d)
    decs = conn.execute("SELECT action, reason FROM decisions WHERE sleeve='PERPS' AND symbol='BTC' ORDER BY id DESC").fetchall()
    reqs = conn.execute("SELECT payload_json FROM queue_messages WHERE topic='flash.request' AND sleeve='PERPS'").fetchall()
    return decs, reqs


def test_perps_skips_when_fundamentals_guard_blocked(tmp_path, monkeypatch):
    conn = _init_temp_db(tmp_path, monkeypatch)
    try:
        decs, reqs = _run_brain_perps(
            conn, monkeypatch,
            {"blocked": True, "kind": "MACRO", "reason": "Macro blackout: US CPI (T-5m)", "event": None},
        )
        assert len(reqs) == 0
        assert any(d["action"] == "SKIP" and "Fundamentals MACRO guard" in d["reason"] for d in decs)
    finally:
        conn.close()


def test_perps_proceeds_when_fundamentals_guard_clear(tmp_path, monkeypatch):
    conn = _init_temp_db(tmp_path, monkeypatch)
    try:
        decs, reqs = _run_brain_perps(
            conn, monkeypatch,
            {"blocked": False, "kind": None, "reason": None, "event": None},
        )
        assert len(reqs) == 1
        assert json.loads(reqs[0]["payload_json"])["symbol"] == "BTC"
    finally:
        conn.close()


# ------------------------------------------------------------------ 4. Polymarket Entry Guard (prediction_poly.py)
def _sample_poly_candidate():
    now = time.time()
    return {
        "coin": "ETH",
        "timeframe": "1h",
        "outcome": "Up",
        "slug": "eth-updown-1h-test",
        "question": "Will ETH go up?",
        "token_id": "tok-eth-up",
        "condition_id": "cond-eth-1h-gb65",
        "start_ts": now - 600,
        "end_ts": now + 3000,
        "s_open": 1550.0,
        "s_now": 1570.0,
        "maker_px": 0.75,
        "best_bid": 0.74,
        "best_ask": 0.76,
        "p_est": 0.85,
        "edge": 0.10,
        "stressed_edge": 0.08,
        "fee_rate": 0.0,
        "tick": 0.01,
        "weight": 0.25,
    }


def test_poly_skips_when_fundamentals_guard_blocked(tmp_path, monkeypatch):
    conn = _init_temp_db(tmp_path, monkeypatch)
    try:
        monkeypatch.setattr(prediction_poly, "_skip_logged", {})
        monkeypatch.setattr(prediction_poly, "intel_gate", lambda c, o: (None, ""))
        monkeypatch.setattr(prediction_poly, "clob_gate", lambda c: (None, ""))
        monkeypatch.setattr(prediction_poly.fundamentals, "check_entry_guard",
                            lambda coin: {"blocked": True, "kind": "NEWS_SHOCK", "reason": "News shock (exploit): ETH bridge exploit", "event": None})
        placed, _notes = prediction_poly.place_maker_orders(conn, {"candidates": [_sample_poly_candidate()]})
        assert placed == 0
        decs = conn.execute("SELECT action, reason FROM decisions WHERE sleeve=? ORDER BY id DESC", (prediction_poly.SLEEVE,)).fetchall()
        assert any(d["action"] == "SKIP" and "Fundamentals NEWS_SHOCK guard" in d["reason"] for d in decs)
    finally:
        conn.close()


def test_poly_proceeds_when_fundamentals_guard_clear(tmp_path, monkeypatch):
    conn = _init_temp_db(tmp_path, monkeypatch)
    try:
        monkeypatch.setattr(prediction_poly, "_skip_logged", {})
        monkeypatch.setattr(prediction_poly, "intel_gate", lambda c, o: (None, ""))
        monkeypatch.setattr(prediction_poly, "clob_gate", lambda c: (None, ""))
        monkeypatch.setattr(prediction_poly.fundamentals, "check_entry_guard",
                            lambda coin: {"blocked": False, "kind": None, "reason": None, "event": None})
        placed, _notes = prediction_poly.place_maker_orders(conn, {"candidates": [_sample_poly_candidate()]})
        assert placed == 1
    finally:
        conn.close()


# ------------------------------------------------------------------ 5. Dashboard /api/intel, /api/state, and HTML
def test_dashboard_exposes_fundamentals_and_renders_panel(tmp_path, monkeypatch):
    conn = _init_temp_db(tmp_path, monkeypatch)
    conn.close()
    cache_file = tmp_path / "fund_cache.json"
    now_ts = datetime(2026, 12, 25, 21, 40, 0, tzinfo=timezone.utc).timestamp()
    cache_file.write_text(json.dumps({
        "updated_at": now_ts,
        "updated_at_cst": "2026-12-25 15:40 CST",
        "feeds_ok": ["Cointelegraph", "Decrypt"],
        "feeds_failed": [],
        "headlines": fundamentals.parse_rss_xml(SAMPLE_RSS, "TestFeed", now_ts=now_ts),
    }), encoding="utf-8")
    monkeypatch.setenv("TIMELESS_FUNDAMENTALS_CACHE", str(cache_file))
    monkeypatch.setattr(fundamentals, "_MEM_CACHE", None)

    # /api/state must never perform network calls
    monkeypatch.setattr(fundamentals.urllib.request, "urlopen",
                        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("network call in /api/state!")))
    st = dashboard.build_state()
    assert "fundamentals_guard" in st
    fg = st["fundamentals_guard"]
    assert fg["guard_status"] in ("CLEAR", "MACRO_BLACKOUT", "NEWS_SHOCK")
    assert fg["next_macro"] is not None
    assert fg["next_macro"]["event_type"] in ("FOMC", "CPI", "NFP")

    # /api/intel includes fundamentals snapshot
    intel_view = dashboard.build_intel()
    assert "fundamentals" in intel_view
    f = intel_view["fundamentals"]
    assert f["ok"] is True
    assert len(f["next_macro_events"]) == 5
    assert len(f["headlines"]) == 3

    # HTML includes [4] INTEL Fundamentals bay & JS renderer
    assert 'id="i46FundBay"' in dashboard.HTML
    assert 'id="i46Fund"' in dashboard.HTML
    assert "FUNDAMENTALS · MACRO CALENDAR &amp; NEWS SHOCK" in dashboard.HTML
    assert "function i46Fund()" in dashboard.HTML
