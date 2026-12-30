"""Per-sleeve and per-symbol performance scorecard (read-only arithmetic on db.sqlite).

Used by dashboard.py (/api/state -> "scorecard") and chief.py (/scorecard, morning report).
Standard library only. Reads closed positions (pnl_usd, net of simulated fees as the
desk records it) and the trades ledger (fee_usd). Nothing is invented.

Definitions
  closed      number of CLOSED positions
  wins/losses pnl_usd > 0 / pnl_usd <= 0
  win_rate    wins / closed * 100 (None when closed == 0)
  avg_win     mean pnl_usd of winning closed positions
  avg_loss    mean pnl_usd of losing closed positions (negative)
  profit_factor  sum(winning pnl) / abs(sum(losing pnl)); "inf" when there are wins
               and no losses, None when there are no wins and no losses
  fees        sum of trades.fee_usd (every simulated fill: entries, exits, kill closes)
  net_pnl     sum of pnl_usd over CLOSED positions
"""

SLEEVES = ("PERPS", "MEMES", "PREDICTION")


def _norm(s):
    s = str(s or "").upper()
    return "MEMES" if s in ("MEME", "MEMES") else s


def _blank():
    return {"closed": 0, "wins": 0, "losses": 0, "gross_win": 0.0, "gross_loss": 0.0, "fees": 0.0,
            "net_pnl": 0.0, "open": 0}


def _finish(d):
    closed = d["closed"]
    gw, gl = d["gross_win"], abs(d["gross_loss"])
    if gl > 0:
        pf = gw / gl
    elif gw > 0:
        pf = "inf"
    else:
        pf = None
    return {
        "closed": closed, "wins": d["wins"], "losses": d["losses"],
        "win_rate": (100.0 * d["wins"] / closed) if closed else None,
        "avg_win": (gw / d["wins"]) if d["wins"] else None,
        "avg_loss": (d["gross_loss"] / d["losses"]) if d["losses"] else None,
        "profit_factor": pf,
        "fees": d["fees"],
        "net_pnl": d["net_pnl"],
        "open": d["open"],
    }


def _has(conn, name):
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def excluded_bug_ids(conn):
    """GB-71: ids of closed trades caused by already-fixed bugs / retired rules (never deleted)."""
    try:
        import db
        return db.excluded_bug_ids(conn)
    except Exception:
        return set()


def compute(conn, include=None, since=None, drop_excluded=True):
    """Return {"by_sleeve": [...], "by_symbol": [...], "totals": {...}} from a sqlite connection.

    include(position_row) -> bool optionally filters positions; since (UTC-6 timestamp string)
    optionally keeps only positions closed / opened at or after that time.
    GB-71: positions listed in excluded_bug_positions are skipped unless drop_excluded=False."""
    sleeves, symbols = {}, {}
    excluded = excluded_bug_ids(conn) if drop_excluded else set()
    import quant_telemetry as _qt90
    _ledger = _qt90.scoped_mode(conn) or "PAPER"
    for s in SLEEVES:
        sleeves[s] = _blank()
    kept_ids = set()
    live_ids = set()
    filtered = include is not None or since is not None
    if since == "":
        since = "9999"  # baseline not initialised yet -> nothing counted since reset
    if _has(conn, "positions"):
        for r in conn.execute("SELECT * FROM positions"):
            # GB-90: default scorecard is PAPER; a dashboard-scoped connection selects one ledger.
            if _qt90.normalize_ledger_mode(_get(r, "mode")) != _ledger:
                live_ids.add(r["id"])
                continue
            if excluded and r["id"] in excluded:
                continue
            if include is not None and not include(r):
                continue
            if since is not None:
                t = r["closed_at"] if r["status"] == "CLOSED" else r["opened_at"]
                if not t or str(t)[:19] < str(since)[:19]:
                    continue
            kept_ids.add(r["id"])
            r = (r["sleeve"], r["symbol"], r["status"], r["pnl_usd"])
            sl = _norm(r[0])
            sym = str(r[1] or "?")
            a = sleeves.setdefault(sl, _blank())
            b = symbols.setdefault((sl, sym), _blank())
            if r[2] == "CLOSED":
                pnl = float(r[3] or 0.0)
                for d in (a, b):
                    d["closed"] += 1
                    d["net_pnl"] += pnl
                    if pnl > 0:
                        d["wins"] += 1
                        d["gross_win"] += pnl
                    else:
                        d["losses"] += 1
                        d["gross_loss"] += pnl
            elif r[2] == "OPEN":
                a["open"] += 1
                b["open"] += 1
    if _has(conn, "trades"):
        fee_rows = []
        _trade_cols = [c[1] for c in conn.execute("PRAGMA table_info(trades)").fetchall()]
        _trade_mode = "mode" if "mode" in _trade_cols else "NULL"
        for _full in conn.execute("SELECT sleeve, symbol, position_id, fee_usd, created_at, " + _trade_mode + " FROM trades"):
            r = tuple(_full)[:5]
            if r[2] is not None and r[2] in live_ids:
                continue
            if r[2] is None and _qt90.normalize_ledger_mode(_full[5]) != _ledger:
                continue
            if filtered:
                if r[2] is not None:
                    if r[2] not in kept_ids:
                        continue
                else:
                    if since is not None and str(r[4] or "")[:19] < str(since)[:19]:
                        continue
                    if include is not None and not include({"sleeve": r[0], "symbol": r[1], "mint": None,
                                                            "exit_reason": None}):
                        continue
            fee_rows.append(r)
        agg = {}
        for r in fee_rows:
            k = (r[0], r[1])
            agg[k] = agg.get(k, 0.0) + float(r[3] or 0.0)
        for r in [(k[0], k[1], v) for k, v in agg.items()]:
            sl = _norm(r[0])
            sleeves.setdefault(sl, _blank())["fees"] += float(r[2] or 0.0)
            symbols.setdefault((sl, str(r[1] or "?")), _blank())["fees"] += float(r[2] or 0.0)
    by_sleeve = []
    order = list(SLEEVES) + [s for s in sleeves if s not in SLEEVES]
    for s in order:
        row = _finish(sleeves[s])
        row["sleeve"] = s
        by_sleeve.append(row)
    tot = _blank()
    for d in sleeves.values():
        for k in tot:
            tot[k] += d[k]
    by_symbol = []
    for (sl, sym), d in symbols.items():
        row = _finish(d)
        row["sleeve"] = sl
        row["symbol"] = sym
        by_symbol.append(row)
    by_symbol.sort(key=lambda x: (-x["net_pnl"], -x["closed"], x["symbol"]))
    return {"by_sleeve": by_sleeve, "by_symbol": by_symbol, "totals": _finish(tot)}


# ---------------------------------------------------------------- clean PAPER baseline views
import re as _re

_FAST_RE = _re.compile(r"^[A-Z0-9]+-(5M|15M)-(UP|DOWN)$")
_HIP4_COIN_RE = _re.compile(r"^#\d+$")


def _get(row, key):
    try:
        return row[key]
    except Exception:
        return None


def is_retired_polymarket(row):
    """PREDICTION rows from the retired Polymarket sleeves: 5m/15m symbols, or a symbol /
    token that is not a Hyperliquid HIP-4 outcome (hip4-<id> / '#<encoding>')."""
    if _norm(_get(row, "sleeve")) != "PREDICTION":
        return False
    sym = str(_get(row, "symbol") or "")
    if sym.startswith("poly-"):
        return False  # GB-19: current Polymarket 15m/1h crypto sleeve is active, not retired
    if _FAST_RE.match(sym) or "-5M-" in sym or "-15M-" in sym:
        return True
    mint = _get(row, "mint")
    if mint is not None and str(mint) != "":
        return not _HIP4_COIN_RE.match(str(mint))
    return not sym.startswith("hip4-")


def is_kill_drill(row):
    """Positions closed by a kill-switch drill / kill button (exit_reason 'KILL SWITCH: ...')."""
    return str(_get(row, "exit_reason") or "").startswith("KILL SWITCH:")


def is_active_strategy(row):
    return not is_retired_polymarket(row) and not is_kill_drill(row)


def compute_scorecard(conn, mode="active"):
    """mode 'active' (default): clean current strategy, excluding retired Polymarket trades and
    KILL SWITCH drill closes. mode 'since_reset': active AND closed/opened at or after
    strategy_baseline_at. mode 'all': full history (still skipping GB-71 exclusions). Nothing is deleted.
    GB-71: every view skips excluded_bug_positions (fixed-bug / retired-rule losses)."""
    mode = (mode or "active").lower()
    if mode == "all":
        return compute(conn)
    if mode == "since_reset":
        import db
        base = db.get_strategy_baseline(conn)
        out = compute(conn, include=is_active_strategy, since=base if base else "")
        out["baseline_at"] = base
        return out
    return compute(conn, include=is_active_strategy)


def compute_all_views(conn):
    """{'scorecard': active, 'scorecard_since_reset': since baseline, 'scorecard_all': full history,
    'strategy_baseline_at': baseline}."""
    import db
    base = db.get_strategy_baseline(conn)
    active = compute(conn, include=is_active_strategy)
    since = compute(conn, include=is_active_strategy, since=base if base else "")
    since["baseline_at"] = base
    full = compute(conn)
    for d, label in ((active, "active"), (since, "since_reset"), (full, "all")):
        d["view"] = label
    out = {"scorecard": active, "scorecard_since_reset": since, "scorecard_all": full,
           "strategy_baseline_at": base}
    try:  # GB-79: measurement-only quant telemetry (markouts, Spearman IC, Perps alpha vs BTC beta)
        import quant_telemetry
        out["quant_telemetry"] = quant_telemetry.compute_quant_metrics(conn)
    except Exception as e:
        out["quant_telemetry"] = {"error": type(e).__name__}
    return out
