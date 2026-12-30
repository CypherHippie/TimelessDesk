"""Kill switch execution. Closes every open position at market (PAPER: simulated
at the real current price; LIVE: cancels live orders, flattens live perp positions,
and immediately reverts runtime mode to PAPER with live_max_usd=0), cancels open
orders, marks the desk killed, and queues a CHIEF ping. Target: under 3 seconds."""
import time

import db
import risk


def trigger(conn, reason, fetch_prices=True):
    t0 = time.time()
    now = db.ts()
    st_before = db.state(conn)
    was_live = bool(st_before and (st_before["mode"] or "PAPER").upper() == "LIVE")
    conn.execute("BEGIN IMMEDIATE")
    if was_live:
        conn.execute(
            "UPDATE desk_state SET kill_switch=1, kill_reason=?, killed_at=?,"
            " mode='PAPER', live_max_usd=0.0, mode_changed_at=?, mode_changed_by='KILL_SWITCH',"
            " updated_at=? WHERE id=1",
            (reason, now, now, now),
        )
    else:
        conn.execute(
            "UPDATE desk_state SET kill_switch=1, kill_reason=?, killed_at=?, updated_at=? WHERE id=1",
            (reason, now, now),
        )
    poly_was_live = False
    try:
        _pr = db.get_poly_runtime(conn)
        poly_was_live = bool(_pr and _pr["poly_mode"] == "LIVE")
        if poly_was_live:
            conn.execute("UPDATE desk_state SET poly_mode='PAPER', poly_live_max_usd=0.0,"
                         " poly_live_max_bet_usd=0.0, poly_mode_changed_at=?, poly_mode_changed_by='KILL_SWITCH'"
                         " WHERE id=1", (now,))
            db.event(conn, "POLY_MODE_CHANGE", "Polymarket LIVE -> PAPER by KILL_SWITCH [LIVE]")
    except Exception as e:
        if "no such" not in str(e).lower():
            raise
    cancelled = conn.execute("UPDATE orders SET status='CANCELLED', updated_at=? WHERE status='OPEN'", (now,)).rowcount
    rows = conn.execute("SELECT * FROM positions WHERE status='OPEN'").fetchall()
    conn.execute("COMMIT")

    live_flatten_note = ""
    if was_live:
        try:
            import live_exec
            fl = live_exec.flatten_all_live_positions(dry_run=False, conn=conn, emergency_close=True)
            live_flatten_note = " LIVE flattened (cancel=%s, closed=%d) and reverted to PAPER." % (
                (fl.get("cancel") or {}).get("cancelled", 0),
                len(fl.get("closed") or []),
            )
            db.event(conn, "KILL_LIVE_FLATTEN", str(fl)[:500])
        except Exception as e:
            live_flatten_note = " LIVE flatten error (%s); reverted to PAPER." % type(e).__name__
            db.event(conn, "KILL_LIVE_FLATTEN_ERROR", type(e).__name__)

        try:  # GB-38: cancel resting Polymarket CLOB orders only if Polymarket LIVE was armed
            import poly_live_exec
            if poly_live_exec.cancel_ready():
                pc = poly_live_exec.cancel_all_orders(conn, dry_run=False, emergency=True)
                db.event(conn, "KILL_POLY_LIVE_CANCEL", str(pc)[:300])
        except Exception as e:
            db.event(conn, "KILL_POLY_LIVE_CANCEL_ERROR", type(e).__name__)

    if not was_live:
        try:
            import poly_live_exec
            if poly_live_exec.cancel_ready():
                _cols = [r[1] for r in conn.execute("PRAGMA table_info(prediction_poly_orders)").fetchall()]
                _pending = 0
                if "live_order_id" in _cols:
                    _pending = conn.execute("SELECT COUNT(*) FROM prediction_poly_orders WHERE status='PENDING'"
                                            " AND live_order_id IS NOT NULL AND TRIM(live_order_id)<>''").fetchone()[0]
                if _pending or poly_was_live:
                    pc = poly_live_exec.cancel_all_orders(conn, dry_run=False, emergency=True)
                    db.event(conn, "KILL_POLY_LIVE_CANCEL", str(pc)[:300])
        except Exception as e:
            db.event(conn, "KILL_POLY_LIVE_CANCEL_ERROR", type(e).__name__)

    closed = []
    paper_pnl_delta = 0.0
    for p in rows:
        # Last price recorded by ALARM from the live market (refreshed every second for
        # perps). No exchange call is made here for PAPER, so CHIEF's /kill path stays fast.
        px = p["last_price"] or p["entry_price"]
        src = "last price recorded by ALARM from live market"
        sgn = 1 if p["side"] == "LONG" else -1
        frac = p["remaining_frac"] if p["remaining_frac"] is not None else 1.0
        gross = sgn * (px / p["entry_price"] - 1.0) * p["size_usd"] * frac
        fee = p["size_usd"] * frac * 0.00045
        pnl = (p["realized_usd"] or 0.0) + gross - fee
        # GB-26: the entry fee was already taken from equity at fill, so equity only moves by
        # gross - exit fee (same formula as flatten_all). LIVE rows never touch PAPER equity.
        if (p["mode"] or "PAPER").upper() != "LIVE":
            paper_pnl_delta += (gross - fee)
        conn.execute("UPDATE positions SET status='CLOSED', closed_at=?, pnl_usd=?, realized_usd=?, remaining_frac=0,"
                     " exit_reason=?, last_price=? WHERE id=?",
                     (db.ts(), pnl, pnl, "KILL SWITCH: " + reason, px, p["id"]))
        conn.execute("INSERT INTO trades (created_at, position_id, sleeve, symbol, side, kind, price, size_usd, fee_usd,"
                     " slippage_pct, mode, note) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                     (db.ts(), p["id"], p["sleeve"], p["symbol"], "SELL" if sgn > 0 else "BUY", "KILL_MARKET_CLOSE",
                      px, p["size_usd"] * frac, fee, None, p["mode"] or "PAPER", "closed at market (%s)" % src))
        closed.append(p["id"])
    if paper_pnl_delta != 0.0:
        conn.execute("UPDATE desk_state SET equity_usd = COALESCE(equity_usd, 0) + ?, updated_at=? WHERE id=1",
                     (paper_pnl_delta, db.ts()))
    elapsed_ms = (time.time() - t0) * 1000.0
    db.publish(conn, "KILL", "chief.alert", "DESK", {
        "text": "KILL SWITCH fired: %s. FLASH stopped, %d positions closed at market, %d orders cancelled in %.0f ms.%s"
                " Desk waits for your 'restart'." % (reason, len(closed), cancelled, elapsed_ms, live_flatten_note)})
    db.event(conn, "KILL", "%s | closed=%s cancelled=%d elapsed_ms=%.1f%s" % (
        reason, closed, cancelled, elapsed_ms, live_flatten_note))
    return {"elapsed_ms": elapsed_ms, "closed": closed, "cancelled": cancelled,
            "reverted_to_paper": was_live,
            "within_deadline": elapsed_ms < risk.KILL_SWITCH_DEADLINE_SECONDS * 1000}


def check_daily_loss(conn):
    st = db.state(conn)
    if st["kill_switch"]:
        return None
    eq, start = st["equity_usd"], st["day_start_equity"]
    if eq is None or not start:
        return None
    chg = eq / start - 1.0
    if chg <= risk.DAILY_LOSS_KILL_PCT:
        return trigger(conn, "daily loss %.2f%% <= %.0f%%" % (chg * 100, risk.DAILY_LOSS_KILL_PCT * 100))
    return None


def flatten_all(conn, reason="FLAT by owner", by="owner"):
    """Close every open position across all sleeves at current live price and cancel open orders,
    WITHOUT tripping the kill switch or stopping the bot."""
    t0 = time.time()
    rm = db.get_runtime_mode(conn)
    is_live = (rm["mode"] == "LIVE" and rm["live_max_usd"] > 0)
    live_note = ""
    if is_live:
        try:
            import live_exec
            lf = live_exec.flatten_all_live_positions(dry_run=False, conn=conn, emergency_close=True)
            live_note = " | LIVE flatten: %d orders cancelled, %d perp(s) closed" % (
                (lf.get("cancel") or {}).get("cancelled", 0), len(lf.get("closed") or []))
        except Exception as e:
            live_note = " | LIVE flatten error: %s" % type(e).__name__

        try:  # GB-38: cancel resting Polymarket CLOB orders only if Polymarket LIVE is armed
            import poly_live_exec
            if poly_live_exec.cancel_ready():
                poly_live_exec.cancel_all_orders(conn, dry_run=False, emergency=True)
        except Exception:
            pass
    if not is_live:
        try:
            import poly_live_exec
            if poly_live_exec.cancel_ready():
                poly_live_exec.cancel_resting_live_orders(conn, "FLAT by owner")
        except Exception:
            pass
    cancelled = conn.execute("UPDATE orders SET status='CANCELLED', updated_at=? WHERE status='OPEN'", (db.ts(),)).rowcount
    opens = conn.execute("SELECT * FROM positions WHERE status='OPEN'").fetchall()
    closed = []
    total_pnl = 0.0
    paper_pnl_delta = 0.0
    for p in opens:
        px = p["last_price"] or p["entry_price"]
        src = "last live price"
        frac = p["remaining_frac"] if p["remaining_frac"] is not None else 1.0
        sgn = 1.0 if p["side"] == "LONG" else -1.0
        gross = sgn * (px / p["entry_price"] - 1.0) * p["size_usd"] * frac
        fee = p["size_usd"] * frac * 0.00045
        pnl = (p["realized_usd"] or 0.0) + gross - fee
        total_pnl += pnl
        if (p["mode"] or "PAPER").upper() != "LIVE":
            paper_pnl_delta += (gross - fee)
        conn.execute(
            "UPDATE positions SET status='CLOSED', closed_at=?, pnl_usd=?, realized_usd=?, remaining_frac=0,"
            " exit_reason=?, last_price=? WHERE id=?",
            (db.ts(), pnl, pnl, "FLAT: " + str(reason), px, p["id"]),
        )
        conn.execute(
            "INSERT INTO trades (created_at, position_id, sleeve, symbol, side, kind, price, size_usd, fee_usd,"
            " slippage_pct, mode, note) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (db.ts(), p["id"], p["sleeve"], p["symbol"], "SELL" if sgn > 0 else "BUY", "FLAT_MARKET_CLOSE",
             px, p["size_usd"] * frac, fee, None, p["mode"] or "PAPER", "flattened by %s (%s)" % (by, src)),
        )
        closed.append({"id": p["id"], "sleeve": p["sleeve"], "symbol": p["symbol"], "side": p["side"],
                       "price": px, "pnl_usd": round(pnl, 4)})
    if paper_pnl_delta != 0.0:
        conn.execute("UPDATE desk_state SET equity_usd = COALESCE(equity_usd, 0) + ?, updated_at=? WHERE id=1",
                     (paper_pnl_delta, db.ts()))
    elapsed_ms = (time.time() - t0) * 1000.0
    db.event(conn, "FLAT", "%s by %s | closed=%d cancelled=%d pnl=$%+.2f elapsed_ms=%.1f%s" % (
        reason, by, len(closed), cancelled, total_pnl, elapsed_ms, live_note))
    db.publish(conn, "FLAT", "chief.alert", "DESK", {
        "text": "FLAT executed by %s: closed %d position(s), cancelled %d order(s), realized $%+.2f (bot still running).%s"
                % (by, len(closed), cancelled, total_pnl, live_note)})
    return {
        "ok": True,
        "closed": closed,
        "cancelled": cancelled,
        "total_pnl_usd": round(total_pnl, 4),
        "elapsed_ms": round(elapsed_ms, 1),
        "live_note": live_note,
    }


def flatten_scoped(conn, scope, reason="FLAT by owner", by="owner"):
    """GB-93: flatten only LIVE or only PAPER. ALL preserves the legacy behavior."""
    scope = str(scope or "").upper()
    if scope == "ALL":
        return flatten_all(conn, reason=reason, by=by)
    if scope not in ("LIVE", "PAPER"):
        raise ValueError("scope must be LIVE, PAPER or ALL")
    t0 = time.time()
    errors = []
    notes = []
    cancelled = 0
    rm = db.get_runtime_mode(conn)
    opens = conn.execute(
        "SELECT * FROM positions WHERE status='OPEN' AND UPPER(COALESCE(mode,'PAPER'))=?", (scope,)).fetchall()

    remaining_exchange = set()
    exchange_verified = False
    if scope == "LIVE":
        has_live_perps = any(p["sleeve"] == "PERPS" for p in opens)
        # The owner explicitly requested LIVE flattening, so check the real exchange even
        # if the desk was switched back to PAPER while live positions remained.
        try:
            import live_exec
            lf = live_exec.flatten_all_live_positions(dry_run=False, conn=conn, emergency_close=True)
            cancelled += int((lf.get("cancel") or {}).get("cancelled") or 0)
            if not lf.get("ok"):
                errors.append("Hyperliquid: %s" % (lf.get("error") or "flatten failed"))
            cancel = lf.get("cancel") or {}
            if cancel and not cancel.get("ok"):
                errors.append("Hyperliquid order cancellation failed: %s" % (cancel.get("error") or "unknown error"))
            after = live_exec.fetch_live_account()
            if after.get("ok"):
                exchange_verified = True
                remaining_exchange = {x.get("coin") for x in (after.get("perp_positions") or [])}
                if remaining_exchange:
                    errors.append("Hyperliquid positions still open: " + ", ".join(sorted(str(x) for x in remaining_exchange)))
            else:
                errors.append("Hyperliquid: could not verify closure (%s)" % (after.get("error") or "unavailable"))
        except Exception as e:
            errors.append("Hyperliquid flatten error: %s" % type(e).__name__)

    # Cancel pending Polymarket entry orders belonging to this scope.
    if db._table_exists(conn, "prediction_poly_orders"):
        for o in conn.execute("SELECT * FROM prediction_poly_orders WHERE status='PENDING'").fetchall():
            keys = o.keys()
            oid = o["live_order_id"] if "live_order_id" in keys else None
            mode = o["mode"] if "mode" in keys else None
            om = "LIVE" if ((oid is not None and str(oid).strip()) or str(mode or "").upper() == "LIVE") else "PAPER"
            if om != scope:
                continue
            if scope == "LIVE":
                try:
                    import poly_live_exec
                    if not oid:
                        raise RuntimeError("missing exchange order id")
                    cr = poly_live_exec.cancel_order(conn, str(oid), dry_run=False, emergency=True)
                    resp = cr.get("response") if isinstance(cr, dict) else None
                    rejected = isinstance(resp, dict) and isinstance(resp.get("not_canceled"), dict) and str(oid) in resp["not_canceled"]
                    if not (cr.get("ok") and not cr.get("noop") and not rejected):
                        errors.append("Polymarket order #%d was not cancelled" % o["id"])
                        continue
                except Exception as e:
                    errors.append("Polymarket order #%d cancellation error: %s" % (o["id"], type(e).__name__))
                    continue
            cancelled += conn.execute(
                "UPDATE prediction_poly_orders SET status='EXPIRED', status_epoch=?, note=? WHERE id=? AND status='PENDING'",
                (time.time(), "FLAT %s by %s" % (scope, by), o["id"])).rowcount

    if "execution_mode" in db._cols(conn, "orders"):
        cancelled += conn.execute(
            "UPDATE orders SET status='CANCELLED', updated_at=? WHERE status='OPEN' AND UPPER(COALESCE(execution_mode,?)) = ?",
            (db.ts(), rm["mode"], scope)).rowcount
    elif rm["mode"] == scope:
        cancelled += conn.execute(
            "UPDATE orders SET status='CANCELLED', updated_at=? WHERE status='OPEN'", (db.ts(),)).rowcount

    if scope == "LIVE" and db._table_exists(conn, "pending_approvals"):
        conn.execute("UPDATE pending_approvals SET status='EXPIRED' WHERE status IN ('PENDING','APPROVED')")

    # Re-read to avoid closing a position that another thread closed meanwhile.
    opens = conn.execute(
        "SELECT * FROM positions WHERE status='OPEN' AND UPPER(COALESCE(mode,'PAPER'))=?", (scope,)).fetchall()
    closed = []
    retained = []
    total_pnl = 0.0
    paper_pnl_delta = 0.0
    for p in opens:
        if scope == "LIVE":
            if p["sleeve"] != "PERPS":
                # Polymarket LIVE is buy-only and settles at expiry. Do not pretend it was sold.
                retained.append(p["id"])
                continue
            if not exchange_verified or p["symbol"] in remaining_exchange:
                retained.append(p["id"])
                continue
        px = p["last_price"] or p["entry_price"]
        frac = p["remaining_frac"] if p["remaining_frac"] is not None else 1.0
        sgn = 1.0 if p["side"] == "LONG" else -1.0
        gross = sgn * (px / p["entry_price"] - 1.0) * p["size_usd"] * frac
        fee = p["size_usd"] * frac * 0.00045
        pnl = (p["realized_usd"] or 0.0) + gross - fee
        conn.execute("BEGIN IMMEDIATE")
        try:
            changed = conn.execute(
                "UPDATE positions SET status='CLOSED', closed_at=?, pnl_usd=?, realized_usd=?, remaining_frac=0,"
                " exit_reason=?, last_price=? WHERE id=? AND status='OPEN' AND UPPER(COALESCE(mode,'PAPER'))=?",
                (db.ts(), pnl, pnl, "FLAT %s: %s" % (scope, reason), px, p["id"], scope)).rowcount
            if changed:
                conn.execute(
                    "INSERT INTO trades (created_at, position_id, sleeve, symbol, side, kind, price, size_usd, fee_usd,"
                    " slippage_pct, mode, note) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                    (db.ts(), p["id"], p["sleeve"], p["symbol"], "SELL" if sgn > 0 else "BUY", "FLAT_MARKET_CLOSE",
                     px, p["size_usd"] * frac, fee, None, scope, "flattened %s by %s" % (scope, by)))
                if scope == "PAPER":
                    conn.execute("UPDATE desk_state SET equity_usd=COALESCE(equity_usd,0)+?, updated_at=? WHERE id=1",
                                 (gross - fee, db.ts()))
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        if changed:
            total_pnl += pnl
            closed.append({"id": p["id"], "sleeve": p["sleeve"], "symbol": p["symbol"], "side": p["side"],
                           "price": px, "pnl_usd": round(pnl, 4), "mode": scope})

    if retained:
        poly_retained = [p["id"] for p in opens if p["id"] in retained and p["sleeve"] != "PERPS"]
        if poly_retained:
            notes.append("%d LIVE Polymarket/outcome position(s) remain open until settlement; this desk cannot sell them early"
                         % len(poly_retained))
    elapsed_ms = (time.time() - t0) * 1000.0
    detail = "%s %s by %s | closed=%d cancelled=%d pnl=$%+.2f" % (scope, reason, by, len(closed), cancelled, total_pnl)
    if notes or errors:
        detail += " | " + " | ".join(notes + errors)
    db.event(conn, "FLAT", detail)
    db.publish(conn, "FLAT", "chief.alert", "DESK", {"text": detail + " (bot still running)."})
    message = "Flatten %s: closed %d position(s) · cancelled %d order(s) · realized $%+.2f" % (
        scope, len(closed), cancelled, total_pnl)
    if notes or errors:
        message += " · " + " · ".join(notes + errors)
    return {"ok": not errors, "scope": scope, "closed": closed, "retained": retained,
            "cancelled": cancelled, "total_pnl_usd": round(total_pnl, 4),
            "elapsed_ms": round(elapsed_ms, 1), "errors": errors, "message": message}
