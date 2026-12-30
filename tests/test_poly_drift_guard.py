import math
import sqlite3
import os
import sys
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import poly_drift_guard as pdg
from drift_guard import DriftGuard, CUSUM_MILD


def test_exact_residual_math():
    # At p = 0.75, fee = 0: sd = sqrt(0.75 * 0.25) = sqrt(0.1875)
    sd75 = math.sqrt(0.75 * 0.25)
    p_eff, e_win, z_raw_w, z_w = pdg.PolyDriftGuard.compute_residuals(0.75, 1.0)
    assert math.isclose(p_eff, 0.75)
    assert math.isclose(e_win, 0.25)
    assert math.isclose(z_raw_w, 0.25 / sd75)
    assert math.isclose(z_w, z_raw_w)

    _, e_loss, z_raw_l, z_l = pdg.PolyDriftGuard.compute_residuals(0.75, 0.0)
    assert math.isclose(e_loss, -0.75)
    assert math.isclose(z_raw_l, -0.75 / sd75)
    assert math.isclose(z_l, z_raw_l)

    # With entry fee f = 0.01 -> p_eff = 0.76
    p_eff_f, e_f, _, _ = pdg.PolyDriftGuard.compute_residuals(0.75, 1.0, fee_per_share=0.01)
    assert math.isclose(p_eff_f, 0.76)
    assert math.isclose(e_f, 0.24)

    # At p = 0.95, single loss raw z = -4.3589 -> clipped to -3.0
    _, _, z_raw_95, z_95 = pdg.PolyDriftGuard.compute_residuals(0.95, 0.0, z_clip=3.0)
    assert z_raw_95 < -4.3
    assert math.isclose(z_95, -3.0)


def test_no_single_loss_false_alarm_at_75c_and_95c():
    for entry in (0.55, 0.75, 0.78, 0.95, 0.98):
        g = pdg.new_guard(warmup_trades=0)
        # Establish 10 normal wins first
        for _ in range(10):
            g.update(entry, 1.0)
        assert g.state == "NORMAL"
        assert g.current_multiplier() == 1.0
        # Single routine loss MUST NOT trigger WARNING or SEVERE
        rec = g.update(entry, 0.0)
        assert rec["state"] == "NORMAL", f"False alarm on single loss at p={entry}: {rec}"
        assert rec["mult"] == 1.0


def test_naive_perps_cusum_fails_on_single_75c_loss():
    # Prove why Perps CUSUM cannot be copied blindly to Polymarket
    perps = DriftGuard(**CUSUM_MILD)
    perps.warmup_trades = 0
    for _ in range(10):
        perps.update((1.0 - 0.75) / 0.75)  # +33.3% win
    rec = perps.update(-1.0)  # single normal -100% binary loss
    assert rec["state"] == "SEVERE"
    assert rec["mult"] == 0.25


def test_step_down_on_sustained_decay_and_recovery():
    g = pdg.new_guard(warmup_trades=5)
    # Warmup with healthy wins
    for _ in range(5):
        g.update(0.75, 1.0)
    assert g.state == "NORMAL"

    # Sustained losses at 75c: 3 losses -> WARNING (0.5x), 5 losses -> SEVERE (0.25x)
    states = []
    for _ in range(5):
        states.append(g.update(0.75, 0.0)["state"])
    assert "WARNING" in states
    assert states[-1] == "SEVERE"
    assert g.current_multiplier() == 0.25

    # Recovery after genuine positive-edge bounce (sequence of wins at 75c)
    for _ in range(15):
        g.update(0.75, 1.0)
    assert g.state == "NORMAL"
    assert g.current_multiplier() == 1.0


def test_strict_defensive_bounds():
    assert pdg.clamp_multiplier(1.5) == 1.0
    assert pdg.clamp_multiplier(0.1) == 0.25
    assert pdg.clamp_multiplier(float("nan")) == 1.0
    assert pdg.clamp_multiplier(float("inf")) == 1.0
    assert pdg.clamp_multiplier("bad") == 1.0
    g = pdg.new_guard(warn_mult=1.5, severe_mult=0.01)
    assert 0.25 <= g.warn_mult <= 1.0
    assert 0.25 <= g.severe_mult <= 1.0


def test_state_serialization_roundtrip():
    g = pdg.new_guard(warmup_trades=3)
    for p, y in [(0.75, 1), (0.76, 0), (0.74, 0), (0.77, 0), (0.75, 1)]:
        g.update(p, y)
    d = g.to_dict()
    g2 = pdg.PolyDriftGuard.from_dict(d)
    assert g2.state == g.state
    assert math.isclose(g2.cusum_neg, g.cusum_neg)
    assert math.isclose(g2.ewma_edge, g.ewma_edge)
    assert g2.n_trades == g.n_trades
    assert g2.win_streak == g.win_streak
    # Subsequent update produces identical result
    r1 = g.update(0.75, 0)
    r2 = g2.update(0.75, 0)
    assert r1 == r2


def test_sqlite_sync_idempotency_and_exclusions():
    conn = sqlite3.connect(":memory:")
    conn.execute(
        "CREATE TABLE positions ("
        " id INTEGER PRIMARY KEY, sleeve TEXT, symbol TEXT, side TEXT, status TEXT,"
        " closed_at TEXT, entry_price REAL, size_usd REAL, pnl_usd REAL, fees_usd REAL)"
    )
    conn.execute("CREATE TABLE excluded_bug_positions (position_id INTEGER PRIMARY KEY)")
    conn.execute("CREATE TABLE events (created_at TEXT, kind TEXT, detail TEXT)")

    # Insert 12 clean poly wins + 1 excluded bug loss + 1 perps loss (must be ignored)
    for i in range(1, 13):
        conn.execute(
            "INSERT INTO positions VALUES (?, 'PREDICTION', 'poly-BTC-15M-UP', 'UP', 'CLOSED', ?, 0.75, 10.0, 3.3333, 0.0)",
            (i, f"2026-12-25 10:{i:02d}:00 UTC-6"),
        )
    conn.execute(
        "INSERT INTO positions VALUES (99, 'PREDICTION', 'poly-BTC-15M-UP', 'UP', 'CLOSED', '2026-12-25 11:00:00 UTC-6', 0.75, 10.0, -10.0, 0.0)"
    )
    conn.execute("INSERT INTO excluded_bug_positions VALUES (99)")
    conn.execute(
        "INSERT INTO positions VALUES (100, 'PERPS', 'BTC', 'LONG', 'CLOSED', '2026-12-25 11:05:00 UTC-6', 90000.0, 100.0, -50.0, 0.0)"
    )

    m1, info1 = pdg.sync_and_multiplier(conn)
    assert m1 == 1.0
    assert info1["n_trades"] == 12
    assert info1["newly_processed"] == 12

    # Second call is idempotent
    m2, info2 = pdg.sync_and_multiplier(conn)
    assert m2 == 1.0
    assert info2["n_trades"] == 12
    assert info2["newly_processed"] == 0

    # Add 4 consecutive losses -> trips WARNING/SEVERE
    for j in range(4):
        conn.execute(
            "INSERT INTO positions VALUES (?, 'PREDICTION', 'poly-ETH-15M-UP', 'UP', 'CLOSED', ?, 0.75, 10.0, -10.0, 0.0)",
            (200 + j, f"2026-12-25 12:{j:02d}:00 UTC-6"),
        )
    m3, info3 = pdg.sync_and_multiplier(conn)
    assert info3["n_trades"] == 16
    assert m3 in (0.5, 0.25)

    # Corrupt state_json gracefully rebuilds from DB without crashing
    conn.execute("UPDATE poly_drift_guard_state SET state_json='NOT_JSON' WHERE id=1")
    m4, info4 = pdg.sync_and_multiplier(conn)
    assert m4 == m3
    assert info4["n_trades"] == 16
    conn.close()
