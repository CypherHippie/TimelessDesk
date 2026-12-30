"""SQLite access for Timeless Desk (WAL mode). Agents communicate ONLY by
inserting/reading rows in queue_messages; they never call each other."""
import json
import os
import sqlite3
import time
from datetime import datetime
from zoneinfo import ZoneInfo

BASE = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.environ.get("TIMELESS_DESK_DB", os.path.join(BASE, "db.sqlite"))
TZ = ZoneInfo("America/Mexico_City")

AGENTS = ("HOUND", "VAULT", "FLASH", "SHADOW", "ALARM", "CASHOUT", "ECHO", "CHIEF")


def now_local():
    return datetime.now(TZ)


def ts():
    return now_local().strftime("%Y-%m-%d %H:%M:%S UTC-6")


def connect(path=None):
    conn = sqlite3.connect(path or DB_PATH, timeout=15, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=15000")
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn


def _cols(conn, table):
    return {r["name"] for r in conn.execute("PRAGMA table_info(%s)" % table)}


def _add_col(conn, table, col, decl):
    if col not in _cols(conn, table):
        conn.execute("ALTER TABLE %s ADD COLUMN %s %s" % (table, col, decl))


POLY_MODE_COLUMNS = (
    ("poly_mode", "TEXT DEFAULT 'PAPER'"),
    ("poly_live_max_usd", "REAL DEFAULT 0.0"),
    ("poly_live_max_bet_usd", "REAL DEFAULT 0.0"),
    ("poly_mode_changed_at", "TEXT"),
    ("poly_mode_changed_by", "TEXT"),
)


def ensure_poly_mode_columns(conn):
    """Additive, idempotent GB-91 migration. Safe when desk and dashboard start together."""
    have = {r[0] for r in conn.execute("SELECT name FROM pragma_table_info('desk_state')")}
    if all(c in have for c, _ in POLY_MODE_COLUMNS):
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        have = {r[0] for r in conn.execute("SELECT name FROM pragma_table_info('desk_state')")}
        for c, decl in POLY_MODE_COLUMNS:
            if c not in have:
                conn.execute("ALTER TABLE desk_state ADD COLUMN %s %s" % (c, decl))
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise


def get_poly_runtime(conn):
    """Return the DB-backed Polymarket mode, or None before the one-time GB-91 migration."""
    cur = conn.execute("SELECT * FROM main.desk_state WHERE id=1")
    row = cur.fetchone()
    if row is None:
        return None
    d = dict(zip([c[0] for c in cur.description], tuple(row)))
    if not d.get("poly_mode_changed_at"):
        return None
    mode = str(d.get("poly_mode") or "PAPER").strip().upper()
    try:
        mx = float(d.get("poly_live_max_usd") or 0.0)
        bet = float(d.get("poly_live_max_bet_usd") or 0.0)
    except (TypeError, ValueError):
        mx = bet = 0.0
    import math
    if mode != "LIVE" or not math.isfinite(mx) or mx <= 0 or not math.isfinite(bet) or bet <= 0:
        mode, mx, bet = "PAPER", 0.0, 0.0
    return {"poly_mode": mode, "poly_live_max_usd": mx, "poly_live_max_bet_usd": min(bet, mx),
            "poly_mode_changed_at": d.get("poly_mode_changed_at"),
            "poly_mode_changed_by": d.get("poly_mode_changed_by")}


def init_db(path=None):
    conn = connect(path)
    c = conn.executescript
    c("""
    CREATE TABLE IF NOT EXISTS desk_state (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        mode TEXT NOT NULL,
        live_max_usd REAL NOT NULL,
        market_mode TEXT NOT NULL,
        kill_switch INTEGER NOT NULL,
        consecutive_losses INTEGER NOT NULL,
        pause_until TEXT,
        updated_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS queue_messages (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        created_at TEXT NOT NULL,
        sender TEXT NOT NULL,
        topic TEXT NOT NULL,
        sleeve TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        processed INTEGER NOT NULL DEFAULT 0
    );
    CREATE TABLE IF NOT EXISTS decisions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        created_at TEXT NOT NULL,
        sleeve TEXT NOT NULL,
        symbol TEXT NOT NULL,
        action TEXT NOT NULL,
        reason TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS positions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        opened_at TEXT NOT NULL,
        closed_at TEXT,
        sleeve TEXT NOT NULL,
        symbol TEXT NOT NULL,
        side TEXT NOT NULL,
        entry_price REAL NOT NULL,
        stop_price REAL NOT NULL,
        size_usd REAL NOT NULL,
        status TEXT NOT NULL,
        pnl_usd REAL DEFAULT 0.0
    );
    CREATE TABLE IF NOT EXISTS lessons (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        created_at TEXT NOT NULL,
        sleeve TEXT NOT NULL,
        symbol TEXT NOT NULL,
        lesson TEXT NOT NULL,
        check_rule TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS trades (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        created_at TEXT NOT NULL,
        position_id INTEGER,
        sleeve TEXT NOT NULL,
        symbol TEXT NOT NULL,
        side TEXT NOT NULL,
        kind TEXT NOT NULL,
        price REAL NOT NULL,
        size_usd REAL NOT NULL,
        fee_usd REAL NOT NULL,
        slippage_pct REAL,
        mode TEXT NOT NULL,
        note TEXT
    );
    CREATE TABLE IF NOT EXISTS orders (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        created_at TEXT NOT NULL,
        sleeve TEXT NOT NULL,
        symbol TEXT NOT NULL,
        side TEXT NOT NULL,
        limit_price REAL NOT NULL,
        size_usd REAL NOT NULL,
        status TEXT NOT NULL,
        updated_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS agent_heartbeats (
        agent TEXT PRIMARY KEY,
        last_beat TEXT NOT NULL,
        last_beat_epoch REAL NOT NULL,
        loop_count INTEGER NOT NULL DEFAULT 0,
        status TEXT NOT NULL,
        detail TEXT
    );
    CREATE TABLE IF NOT EXISTS queue_cursors (
        consumer TEXT PRIMARY KEY,
        last_id INTEGER NOT NULL
    );
    CREATE TABLE IF NOT EXISTS paper_nights (
        night TEXT PRIMARY KEY,
        started_at TEXT NOT NULL,
        ended_at TEXT,
        start_equity REAL,
        end_equity REAL,
        trades INTEGER DEFAULT 0,
        crashes INTEGER DEFAULT 0,
        kill_events INTEGER DEFAULT 0,
        clean INTEGER,
        notes TEXT
    );
    CREATE TABLE IF NOT EXISTS events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        created_at TEXT NOT NULL,
        kind TEXT NOT NULL,
        detail TEXT
    );
    CREATE TABLE IF NOT EXISTS pending_approvals (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        created_at TEXT NOT NULL,
        expires_at TEXT NOT NULL,
        sleeve TEXT NOT NULL,
        symbol TEXT NOT NULL,
        side TEXT NOT NULL,
        entry_price REAL NOT NULL,
        stop_price REAL NOT NULL,
        size_usd REAL NOT NULL,
        reason TEXT,
        payload_json TEXT,
        status TEXT NOT NULL DEFAULT 'PENDING',
        decided_at TEXT,
        decided_by TEXT
    );
    CREATE INDEX IF NOT EXISTS idx_q_topic ON queue_messages(topic, id);
    CREATE INDEX IF NOT EXISTS idx_dec_created ON decisions(created_at);
    """)
    # desk_state extra columns (keep Step 2 columns intact)
    for col, decl in [
        ("equity_usd", "REAL"), ("day_start_equity", "REAL"), ("day_key", "TEXT"),
        ("kill_reason", "TEXT"), ("killed_at", "TEXT"), ("btc_px", "REAL"),
        ("sol_px", "REAL"), ("btc_1h_pct", "REAL"), ("sol_1h_pct", "REAL"),
        ("market_updated_at", "TEXT"), ("last_morning_report", "TEXT"),
        ("started_at", "TEXT"), ("mode_changed_at", "TEXT"), ("mode_changed_by", "TEXT"),
        ("live_readiness_json", "TEXT"), ("live_readiness_at", "TEXT"), ("live_equity_usd", "REAL"),
        ("strategy_baseline_at", "TEXT"),
        ("entries_paused", "INTEGER DEFAULT 0"),
        ("live_level", "TEXT DEFAULT 'L1'"),
        ("live_armed_at", "TEXT"),
        ("live_peak_equity", "REAL"),
        ("paper_faucet_total_usd", "REAL DEFAULT 0"),  # GB-17: PAPER faucet deposits (not trading P&L)
        ("paper_weekly_reset_at", "TEXT"),  # GB-23: PAPER-only weekly-loss window reset (ignored in LIVE)
    ] + list(POLY_MODE_COLUMNS):
        _add_col(conn, "desk_state", col, decl)
    for col, decl in [
        ("qty", "REAL"), ("mint", "TEXT"), ("margin_usd", "REAL"),
        ("stop_placed_at", "TEXT"), ("filled_at", "TEXT"), ("tier_hit", "INTEGER DEFAULT 0"),
        ("peak_price", "REAL"), ("fees_usd", "REAL DEFAULT 0"), ("mode", "TEXT"),
        ("alarm_seen_at", "REAL"), ("entry_funding", "REAL"), ("entry_liq_usd", "REAL"),
        ("entry_mint_sig", "TEXT"), ("exit_reason", "TEXT"), ("last_price", "REAL"),
        ("remaining_frac", "REAL DEFAULT 1.0"), ("realized_usd", "REAL DEFAULT 0"),
    ]:
        _add_col(conn, "positions", col, decl)
    _add_col(conn, "queue_messages", "created_epoch", "REAL")
    _add_col(conn, "orders", "execution_mode", "TEXT")
    ensure_pause_columns(conn)
    row = conn.execute("SELECT id FROM desk_state WHERE id=1").fetchone()
    if row is None:
        conn.execute(
            "INSERT INTO desk_state (id, mode, live_max_usd, market_mode, kill_switch,"
            " consecutive_losses, updated_at) VALUES (1,'PAPER',0.0,'CALM',0,0,?)", (ts(),))
    import risk
    st = conn.execute("SELECT equity_usd FROM desk_state WHERE id=1").fetchone()
    b = conn.execute("SELECT strategy_baseline_at FROM desk_state WHERE id=1").fetchone()
    if b is None or not b[0]:
        conn.execute("UPDATE desk_state SET strategy_baseline_at=? WHERE id=1", (ts(),))
    if st["equity_usd"] is None:
        conn.execute("UPDATE desk_state SET equity_usd=?, day_start_equity=? WHERE id=1",
                     (risk.PAPER_STARTING_EQUITY_USD, risk.PAPER_STARTING_EQUITY_USD))
    ensure_excluded_bug_table(conn)
    conn.close()



def ensure_excluded_bug_table(conn):
    """Fresh installs: create the (empty) GB-71 exclusion table so reports and Chief queries
    that reference excluded_bug_positions work on a brand-new database."""
    conn.execute("""CREATE TABLE IF NOT EXISTS excluded_bug_positions (
        position_id INTEGER PRIMARY KEY, category TEXT NOT NULL, reason TEXT NOT NULL,
        pnl_usd REAL, excluded_at TEXT)""")
    # Fresh installs: prediction_poly_orders.mode is otherwise only added lazily on the first LIVE order,
    # and local reports filter orders by it.
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(prediction_poly_orders)")}
        if cols and "mode" not in cols:
            conn.execute("ALTER TABLE prediction_poly_orders ADD COLUMN mode TEXT")
    except Exception:
        pass

def state(conn):
    return conn.execute("SELECT * FROM desk_state WHERE id=1").fetchone()


def publish(conn, sender, topic, sleeve, payload):
    cur = conn.execute(
        "INSERT INTO queue_messages (created_at, sender, topic, sleeve, payload_json, processed, created_epoch)"
        " VALUES (?,?,?,?,?,0,?)",
        (ts(), sender, topic, sleeve, json.dumps(payload, default=str), time.time()))
    return cur.lastrowid


def consume(conn, consumer, topics, limit=200):
    """Read new messages for a consumer using its own cursor (fan-out safe)."""
    row = conn.execute("SELECT last_id FROM queue_cursors WHERE consumer=?", (consumer,)).fetchone()
    if row is None:
        # new consumer starts at the current tail, but sees messages from the last 5 minutes
        tail = conn.execute("SELECT COALESCE(MAX(id),0) AS m FROM queue_messages WHERE created_epoch < ?",
                            (time.time() - 300,)).fetchone()["m"]
        conn.execute("INSERT INTO queue_cursors (consumer, last_id) VALUES (?,?)", (consumer, tail))
        last = tail
    else:
        last = row["last_id"]
    marks = ",".join("?" for _ in topics)
    # GB-41: pin the scan window first so a message published while we read can never be
    # skipped by the cursor advance below.
    window_max = conn.execute("SELECT COALESCE(MAX(id),0) AS m FROM queue_messages").fetchone()["m"]
    rows = conn.execute(
        "SELECT * FROM queue_messages WHERE id > ? AND id <= ? AND topic IN (%s) ORDER BY id LIMIT ?" % marks,
        (last, window_max, *topics, limit)).fetchall()
    if rows and len(rows) >= limit:
        # limit capped the matching rows: advance only to the last returned match so the
        # remaining matching messages are still delivered on the next call
        new_last = rows[-1]["id"]
    else:
        # every matching message in the window was returned (even if none matched):
        # skip past the inspected non-matching messages up to the window end
        new_last = max(last, window_max)
    if new_last > last:
        conn.execute("UPDATE queue_cursors SET last_id=? WHERE consumer=?", (new_last, consumer))
    if rows:
        conn.executemany("UPDATE queue_messages SET processed=1 WHERE id=?", [(r["id"],) for r in rows])
    out = []
    for r in rows:
        d = dict(r)
        try:
            d["payload"] = json.loads(r["payload_json"])
        except Exception:
            d["payload"] = {}
        out.append(d)
    return out


def latest(conn, topic, sleeve=None, symbol=None, max_age=None):
    q = "SELECT * FROM queue_messages WHERE topic=?"
    args = [topic]
    if sleeve:
        q += " AND sleeve=?"
        args.append(sleeve)
    q += " ORDER BY id DESC LIMIT 50"
    for r in conn.execute(q, args):
        if max_age is not None and r["created_epoch"] and time.time() - r["created_epoch"] > max_age:
            return None
        try:
            p = json.loads(r["payload_json"])
        except Exception:
            continue
        if symbol is None or p.get("symbol") == symbol:
            p["_created_epoch"] = r["created_epoch"]
            p["_id"] = r["id"]
            return p
    return None


import threading as _gb98c_threading
decision_context = _gb98c_threading.local()

def decide(conn, sleeve, symbol, action, reason):
    reason = " ".join(str(reason).split())
    _tag = getattr(decision_context, "mode", None)
    if _tag and not reason.startswith("[" + _tag + "]"):
        reason = "[" + _tag + "] " + reason
    conn.execute("INSERT INTO decisions (created_at, sleeve, symbol, action, reason) VALUES (?,?,?,?,?)",
                 (ts(), sleeve, symbol, action, reason))


def heartbeat(conn, agent, status="OK", detail=None):
    conn.execute(
        "INSERT INTO agent_heartbeats (agent, last_beat, last_beat_epoch, loop_count, status, detail)"
        " VALUES (?,?,?,1,?,?) ON CONFLICT(agent) DO UPDATE SET last_beat=excluded.last_beat,"
        " last_beat_epoch=excluded.last_beat_epoch, loop_count=loop_count+1, status=excluded.status,"
        " detail=excluded.detail",
        (agent, ts(), time.time(), status, detail))


def event(conn, kind, detail):
    conn.execute("INSERT INTO events (created_at, kind, detail) VALUES (?,?,?)", (ts(), kind, str(detail)))


PILOT_DAYS = 7.0
PILOT_SIZE_MULT = 0.25


def _table_exists(conn, name):
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def _parse_ts(s):
    if not s:
        return None
    try:
        return datetime.strptime(str(s)[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=TZ)
    except Exception:
        return None


def ensure_pause_columns(conn):
    """GB-93: additive, idempotent migration for independent LIVE/PAPER pauses."""
    wanted = ("paused", "live_paused", "paper_paused")
    have = _cols(conn, "desk_state")
    if all(c in have for c in wanted):
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        have = _cols(conn, "desk_state")
        if "entries_paused" not in have:
            conn.execute("ALTER TABLE desk_state ADD COLUMN entries_paused INTEGER DEFAULT 0")
        legacy = conn.execute("SELECT entries_paused FROM desk_state WHERE id=1").fetchone()
        initial = 1 if legacy and legacy[0] else 0
        for c in wanted:
            if c not in have:
                conn.execute("ALTER TABLE desk_state ADD COLUMN %s INTEGER NOT NULL DEFAULT 0" % c)
                conn.execute("UPDATE desk_state SET %s=?" % c, (initial,))
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise


def pause_state(conn):
    """Read-only pause flags. Before migration, inherit the legacy global pause."""
    cur = conn.execute("SELECT * FROM desk_state WHERE id=1")
    row = cur.fetchone()
    if row is None:
        return {"paused": 0, "live_paused": 0, "paper_paused": 0}
    d = dict(zip([c[0] for c in cur.description], tuple(row)))
    legacy = 1 if d.get("entries_paused") else 0
    live = d.get("live_paused")
    paper = d.get("paper_paused")
    live = legacy if live is None else int(bool(live))
    paper = legacy if paper is None else int(bool(paper))
    return {"paused": int(bool(live and paper)), "live_paused": live, "paper_paused": paper}


def is_entries_paused(conn, mode):
    ps = pause_state(conn)
    return bool(ps["live_paused"] if str(mode or "PAPER").upper() == "LIVE" else ps["paper_paused"])


def get_entries_paused(conn):
    """Legacy global getter: True only when both LIVE and PAPER entries are paused."""
    return bool(pause_state(conn)["paused"])


def _write_pause(conn, scope, paused):
    ensure_pause_columns(conn)
    val = 1 if paused else 0
    conn.execute("BEGIN IMMEDIATE")
    try:
        ps = pause_state(conn)
        live = val if scope in ("LIVE", "ALL") else ps["live_paused"]
        paper = val if scope in ("PAPER", "ALL") else ps["paper_paused"]
        both = int(bool(live and paper))
        conn.execute(
            "UPDATE desk_state SET live_paused=?, paper_paused=?, paused=?, entries_paused=?, updated_at=? WHERE id=1",
            (live, paper, both, both, ts()))
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return pause_state(conn)


def set_scoped_entries_paused(conn, scope, paused, by="owner"):
    scope = str(scope or "").upper()
    if scope not in ("LIVE", "PAPER", "ALL"):
        raise ValueError("scope must be LIVE, PAPER or ALL")
    if scope == "ALL":
        set_entries_paused(conn, paused, by=by)
        return pause_state(conn)
    before = pause_state(conn)
    ps = _write_pause(conn, scope, paused)
    event(conn, "ENTRIES_PAUSED" if paused else "ENTRIES_RESUMED",
          "%s entries %s by %s" % (scope, "PAUSED" if paused else "RESUMED", by))
    if scope == "PAPER" and not paused and before["paper_paused"] and by != "paper_faucet":
        paper_weekly_reset(conn, by="resume:%s" % by)
    return ps


def set_entries_paused(conn, paused, by="owner"):
    val = 1 if paused else 0
    _write_pause(conn, "ALL", val)
    event(conn, "ENTRIES_PAUSED" if val else "ENTRIES_RESUMED",
          "entries %s by %s" % ("PAUSED (/stop)" if val else "RESUMED (/resume)", by))
    # GB-23: resuming entries in PAPER starts a fresh weekly-loss window (LIVE never resets).
    # The PAPER faucet logs its own reset, so skip the duplicate here.
    if not val and by != "paper_faucet":
        paper_weekly_reset(conn, by="resume:%s" % by)
    return bool(val)


def get_paper_weekly_reset_at(conn):
    """GB-23: stored PAPER weekly-loss window reset timestamp (same format as positions.closed_at), or None."""
    if "paper_weekly_reset_at" not in _cols(conn, "desk_state"):
        return None
    row = conn.execute("SELECT paper_weekly_reset_at FROM desk_state WHERE id=1").fetchone()
    return row[0] if row is not None and row[0] else None


def paper_weekly_reset(conn, by="owner"):
    """GB-23: PAPER only. Start the -6% weekly-loss window fresh from now.
    Never deletes or edits historical positions/trades. No-op (returns None) outside PAPER mode."""
    rm = get_runtime_mode(conn)
    if rm["mode"] != "PAPER" or float(rm["live_max_usd"] or 0.0) > 0.0:
        return None
    _add_col(conn, "desk_state", "paper_weekly_reset_at", "TEXT")
    now = ts()
    conn.execute("UPDATE desk_state SET paper_weekly_reset_at=?, updated_at=? WHERE id=1", (now, now))
    event(conn, "PAPER_WEEKLY_RESET",
          "PAPER weekly loss window restarted at %s by %s; PAPER closes before this no longer count "
          "toward the -6%% weekly limit (history kept; new losses after this still count)" % (now, by))
    return now


def pilot_status(conn, now=None):
    """Compute 7-day LIVE Pilot stage status (0.25x size during first 7 days of LIVE)."""
    st = state(conn)
    if st is None:
        return {"pilot_active": False, "pilot_days_remaining": 0.0, "pilot_size_mult": 1.0}
    keys = st.keys()
    mode = (st["mode"] or "PAPER").strip().upper()
    armed_raw = st["live_armed_at"] if "live_armed_at" in keys else None
    if mode != "LIVE" or not armed_raw:
        return {"pilot_active": False, "pilot_days_remaining": 0.0, "pilot_size_mult": 1.0}
    armed_dt = _parse_ts(armed_raw)
    if armed_dt is None:
        return {"pilot_active": True, "pilot_days_remaining": PILOT_DAYS, "pilot_size_mult": PILOT_SIZE_MULT}
    cur = now or now_local()
    elapsed_days = max(0.0, (cur - armed_dt).total_seconds() / 86400.0)
    rem = max(0.0, PILOT_DAYS - elapsed_days)
    active = rem > 0.0
    return {
        "pilot_active": active,
        "pilot_days_remaining": round(rem, 2),
        "pilot_size_mult": PILOT_SIZE_MULT if active else 1.0,
    }


def get_runtime_mode(conn):
    st = state(conn)
    if st is None:
        return {
            "mode": "PAPER", "live_max_usd": 0.0, "mode_changed_at": None, "mode_changed_by": None,
            "live_level": "L1", "live_armed_at": None, "entries_paused": False,
            "pilot_active": False, "pilot_days_remaining": 0.0, "pilot_size_mult": 1.0,
        }
    mode = (st["mode"] or "PAPER").strip().upper()
    if mode not in ("PAPER", "LIVE"):
        mode = "PAPER"
    try:
        mx = float(st["live_max_usd"] or 0.0)
    except Exception:
        mx = 0.0
    if mode != "LIVE" or mx <= 0.0:
        mode = "PAPER"
        mx = 0.0
    keys = st.keys()
    lvl = (st["live_level"] if "live_level" in keys and st["live_level"] else "L1").strip().upper()
    if lvl not in ("L1", "L2"):
        lvl = "L1"
    armed_at = st["live_armed_at"] if "live_armed_at" in keys else None
    ps = pilot_status(conn)
    return {
        "mode": mode,
        "live_max_usd": mx,
        "mode_changed_at": st["mode_changed_at"] if "mode_changed_at" in keys else None,
        "mode_changed_by": st["mode_changed_by"] if "mode_changed_by" in keys else None,
        "live_level": lvl,
        "live_armed_at": armed_at,
        "entries_paused": bool(st["entries_paused"]) if "entries_paused" in keys else False,
        "pilot_active": ps["pilot_active"],
        "pilot_days_remaining": ps["pilot_days_remaining"],
        "pilot_size_mult": ps["pilot_size_mult"],
    }


def set_runtime_mode(conn, mode, live_max_usd=0.0, changed_by="owner", live_level=None):
    m = (mode or "PAPER").strip().upper()
    if m not in ("PAPER", "LIVE"):
        raise ValueError("Invalid mode: %s" % mode)
    mx = float(live_max_usd or 0.0)
    if m == "PAPER":
        mx = 0.0
    elif mx <= 0.0:
        raise ValueError("LIVE mode requires live_max_usd > 0")
    lvl = (live_level or "L1").strip().upper()
    if lvl not in ("L1", "L2"):
        raise ValueError("Invalid live_level: %s (expected L1 or L2)" % live_level)
    now = ts()
    prev = state(conn)
    prev_mode = prev["mode"] if prev else "PAPER"
    prev_max = float(prev["live_max_usd"] or 0.0) if prev else 0.0
    prev_keys = prev.keys() if prev else []
    prev_armed = prev["live_armed_at"] if "live_armed_at" in prev_keys else None
    armed_at = prev_armed
    if m == "LIVE" and (prev_mode != "LIVE" or not prev_armed):
        armed_at = now
    live_eq = prev["live_equity_usd"] if "live_equity_usd" in prev_keys else None
    if m == "LIVE":
        conn.execute(
            "UPDATE desk_state SET mode=?, live_max_usd=?, live_level=?, live_armed_at=?,"
            " live_peak_equity=COALESCE(?, live_peak_equity), mode_changed_at=?, mode_changed_by=?, updated_at=? WHERE id=1",
            (m, mx, lvl, armed_at, live_eq, now, str(changed_by), now),
        )
    else:
        conn.execute(
            "UPDATE desk_state SET mode=?, live_max_usd=?, mode_changed_at=?, mode_changed_by=?, updated_at=? WHERE id=1",
            (m, mx, now, str(changed_by), now),
        )
    event(conn, "MODE_CHANGE", "%s ($%.2f) -> %s %s ($%.2f) by %s" % (prev_mode, prev_max, m, lvl, mx, changed_by))
    return {
        "mode": m, "live_max_usd": mx, "live_level": lvl, "live_armed_at": armed_at,
        "mode_changed_at": now, "mode_changed_by": str(changed_by),
    }


def weekly_realized_pnl_pct(conn, now=None, mode=None):
    """Rolling 7-day closed realized PnL (excluding KILL SWITCH drills) as % of equity."""
    st = state(conn)
    if st is None:
        return {"pnl_usd": 0.0, "pnl_pct": 0.0, "equity_usd": 0.0, "closed_count": 0}
    rm = get_runtime_mode(conn)
    cur_mode = str(mode).upper() if mode is not None else rm["mode"]
    eq = float((st["live_equity_usd"] if cur_mode == "LIVE" and st["live_equity_usd"] else st["equity_usd"]) or 0.0)
    cur = now or now_local()
    cutoff_epoch = cur.timestamp() - 7.0 * 86400.0
    # GB-23: PAPER only -> window starts at max(now - 7 days, paper_weekly_reset_at). LIVE ignores the reset.
    reset_at = get_paper_weekly_reset_at(conn) if cur_mode == "PAPER" else None
    reset_dt = _parse_ts(reset_at) if reset_at else None
    if reset_dt is not None and reset_dt.timestamp() > cutoff_epoch:
        cutoff_epoch = reset_dt.timestamp()
    else:
        reset_at = None if reset_dt is None else reset_at
    rows = conn.execute(
        "SELECT closed_at, pnl_usd, exit_reason, sleeve, COALESCE(mode, 'PAPER') AS m"
        " FROM positions WHERE status='CLOSED' AND closed_at IS NOT NULL"
        + excluded_bug_clause(conn)  # GB-71: fixed-bug losses cleaned out of live PnL
    ).fetchall()
    # GB-71: the weekly % keeps its pre-clean-up equity baseline (undo recorded equity shifts)
    # GB-96: those adjustments belong only to PAPER. Applying them to LIVE made the
    # baseline negative and forced the LIVE weekly loss percentage to zero.
    eq_base = eq - pnl_adjustment_total(conn) if cur_mode != "LIVE" else eq
    pnl = 0.0
    cnt = 0
    for r in rows:
        if (r["m"] or "PAPER").upper() != cur_mode:
            continue
        # LIVE Hyperliquid weekly limit uses Hyperliquid results only; Polymarket has its own wallet.
        if cur_mode == "LIVE" and r["sleeve"] == "PREDICTION":
            continue
        er = r["exit_reason"] or ""
        if er.startswith("KILL SWITCH:"):
            continue
        dt = _parse_ts(r["closed_at"])
        if dt is not None and dt.timestamp() >= cutoff_epoch:
            pnl += float(r["pnl_usd"] or 0.0)
            cnt += 1
    pct = (pnl / eq_base) if eq_base > 0 else 0.0
    return {"pnl_usd": round(pnl, 4), "pnl_pct": round(pct, 6), "equity_usd": eq, "closed_count": cnt,
            "weekly_reset_at": reset_at if cur_mode == "PAPER" else None,
            "paper_weekly_reset_at": get_paper_weekly_reset_at(conn),
            "window_mode": cur_mode}


def create_pending_approval(conn, sleeve, symbol, side, entry_price, stop_price, size_usd,
                            reason="", payload=None, ttl_seconds=300):
    now_dt = now_local()
    created = now_dt.strftime("%Y-%m-%d %H:%M:%S UTC-6")
    from datetime import timedelta
    expires = (now_dt + timedelta(seconds=int(ttl_seconds))).strftime("%Y-%m-%d %H:%M:%S UTC-6")
    cur = conn.execute(
        "INSERT INTO pending_approvals (created_at, expires_at, sleeve, symbol, side, entry_price,"
        " stop_price, size_usd, reason, payload_json, status) VALUES (?,?,?,?,?,?,?,?,?,?,'PENDING')",
        (created, expires, sleeve, symbol, side, float(entry_price), float(stop_price), float(size_usd),
         str(reason or ""), json.dumps(payload or {}, default=str)),
    )
    aid = cur.lastrowid
    event(conn, "L1_APPROVAL_CREATED", "#%d %s %s %s $%.2f @ %.8g (expires %s)" % (
        aid, sleeve, side, symbol, float(size_usd), float(entry_price), expires))
    return aid


def expire_pending_approvals(conn, now=None):
    if not _table_exists(conn, "pending_approvals"):
        return 0
    cur = now or now_local()
    rows = conn.execute("SELECT id, expires_at FROM pending_approvals WHERE status='PENDING'").fetchall()
    expired = 0
    now_s = cur.strftime("%Y-%m-%d %H:%M:%S UTC-6")
    for r in rows:
        edt = _parse_ts(r["expires_at"])
        if edt is not None and cur >= edt:
            conn.execute("UPDATE pending_approvals SET status='EXPIRED', decided_at=?, decided_by='timeout' WHERE id=?",
                         (now_s, r["id"]))
            expired += 1
    return expired


def list_pending_approvals(conn, status="PENDING", limit=20):
    """Read-only safe listing of pending_approvals."""
    if not _table_exists(conn, "pending_approvals"):
        return []
    now = now_local()
    if status:
        rows = conn.execute(
            "SELECT * FROM pending_approvals WHERE status=? ORDER BY id DESC LIMIT ?", (status, int(limit))
        ).fetchall()
    else:
        rows = conn.execute("SELECT * FROM pending_approvals ORDER BY id DESC LIMIT ?", (int(limit),)).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        if status == "PENDING":
            edt = _parse_ts(d.get("expires_at"))
            if edt is not None and now >= edt:
                continue
        try:
            d["payload"] = json.loads(d.get("payload_json") or "{}")
        except Exception:
            d["payload"] = {}
        out.append(d)
    return out


def decide_pending_approval(conn, approval_id, decision, decided_by="owner", now=None):
    dec = (decision or "").strip().upper()
    if dec not in ("APPROVED", "REJECTED"):
        raise ValueError("Invalid decision: %s" % decision)
    if not _table_exists(conn, "pending_approvals"):
        return None
    row = conn.execute("SELECT * FROM pending_approvals WHERE id=?", (int(approval_id),)).fetchone()
    if row is None:
        return None
    if row["status"] != "PENDING":
        return {"ok": False, "id": row["id"], "status": row["status"], "error": "Already %s" % row["status"]}
    cur = now or now_local()
    edt = _parse_ts(row["expires_at"])
    now_s = cur.strftime("%Y-%m-%d %H:%M:%S UTC-6")
    if edt is not None and cur >= edt:
        conn.execute("UPDATE pending_approvals SET status='EXPIRED', decided_at=?, decided_by='timeout' WHERE id=?",
                     (now_s, row["id"]))
        return {"ok": False, "id": row["id"], "status": "EXPIRED", "error": "Approval expired"}
    conn.execute("UPDATE pending_approvals SET status=?, decided_at=?, decided_by=? WHERE id=?",
                 (dec, now_s, str(decided_by), row["id"]))
    event(conn, "L1_APPROVAL_%s" % dec, "#%d %s %s %s by %s" % (
        row["id"], row["sleeve"], row["side"], row["symbol"], decided_by))
    return {"ok": True, "id": row["id"], "status": dec, "sleeve": row["sleeve"], "symbol": row["symbol"], "side": row["side"]}


def consume_approved_entries(conn, sleeve=None):
    """Fetch APPROVED entries for a sleeve and mark them EXECUTED so each executes once."""
    if not _table_exists(conn, "pending_approvals"):
        return []
    if sleeve:
        rows = conn.execute(
            "SELECT * FROM pending_approvals WHERE status='APPROVED' AND sleeve=? ORDER BY id ASC", (sleeve,)
        ).fetchall()
    else:
        rows = conn.execute("SELECT * FROM pending_approvals WHERE status='APPROVED' ORDER BY id ASC").fetchall()
    out = []
    for r in rows:
        conn.execute("UPDATE pending_approvals SET status='EXECUTED' WHERE id=?", (r["id"],))
        d = dict(r)
        try:
            d["payload"] = json.loads(d.get("payload_json") or "{}")
        except Exception:
            d["payload"] = {}
        out.append(d)
    return out


def save_live_readiness(conn, payload):
    now = ts()
    eq = None
    acct = payload.get("account_summary") or {}
    try:
        eq = float(acct.get("total_equity_usd"))
    except Exception:
        eq = None
    # GB-96: a failed read must not erase the last known live equity.
    if acct.get("ok") is False:
        eq = None
    conn.execute(
        "UPDATE desk_state SET live_readiness_json=?, live_readiness_at=?,"
        " live_equity_usd=COALESCE(?, live_equity_usd) WHERE id=1",
        (json.dumps(payload, default=str), now, eq),
    )


def get_live_readiness(conn):
    st = state(conn)
    if st is None or "live_readiness_json" not in st.keys():
        return None
    raw = st["live_readiness_json"]
    if not raw:
        return None
    try:
        return json.loads(raw)
    except Exception:
        return None


# ---------------------------------------------------------------- PAPER scorecard baseline
def get_strategy_baseline(conn):
    """Current PAPER scorecard baseline (local UTC-6 timestamp string), or None if unset.
    Safe on READ-ONLY connections (dashboard.py opens db.sqlite read-only): it never writes.
    init_db() (run by desk.py at start) adds the column and initialises it to 'now' if unset.
    Never deletes or modifies any historical row."""
    if "strategy_baseline_at" not in _cols(conn, "desk_state"):
        return None
    row = conn.execute("SELECT strategy_baseline_at FROM desk_state WHERE id=1").fetchone()
    return (row[0] if row is not None else None) or None


def set_strategy_baseline(conn, when=None):
    """Move the PAPER scorecard baseline to 'when' (default now, UTC-6). No rows are deleted."""
    get_strategy_baseline(conn)  # ensure column exists
    val = when or ts()
    conn.execute("UPDATE desk_state SET strategy_baseline_at=? WHERE id=1", (val,))
    event(conn, "SCORECARD_BASELINE", "PAPER scorecard baseline reset to %s (no rows deleted)" % val)
    return val



# ---------------------------------------------------------------- GB-12 smart Perps cooldowns
# Perps losses no longer create permanent symbol bans. A *real* loss (>= 0.5% of trade size)
# on (symbol, side) records a cooldown lesson encoded in check_rule as
#   perps_cooldown:<SYMBOL>:<SIDE>:<expires_epoch>:<loss_epoch>
# 1st qualifying loss on (symbol, side) in the last 24h -> 4h cooldown; 2nd or more -> 12h.
# Legacy permanent PERPS "symbol:<COIN>" lessons are ignored (they never block again).
PERPS_COOLDOWN_MIN_LOSS_FRAC = 0.005
PERPS_COOLDOWN_FIRST_H = 4.0
PERPS_COOLDOWN_REPEAT_H = 12.0
PERPS_COOLDOWN_WINDOW_H = 24.0


def _parse_local_ts(s):
    try:
        return datetime.strptime(str(s)[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=TZ).timestamp()
    except Exception:
        return None


def parse_perps_cooldown(rule):
    """Return (symbol, side, expires_epoch, loss_epoch) or None."""
    parts = str(rule or "").split(":")
    if len(parts) != 5 or parts[0] != "perps_cooldown":
        return None
    try:
        return parts[1], parts[2].upper(), float(parts[3]), float(parts[4])
    except Exception:
        return None


def lesson_mode(lesson):
    """GB-96: legacy lessons are PAPER unless explicitly marked LIVE."""
    keys = lesson.keys()
    if "mode" in keys and lesson["mode"]:
        return "LIVE" if str(lesson["mode"]).upper() == "LIVE" else "PAPER"
    return "LIVE" if "[LIVE]" in str(lesson["lesson"] or "") else "PAPER"


def record_perps_cooldown(conn, symbol, side, pnl_usd, size_usd, reason="", now=None, mode="PAPER"):
    """Record a directional cooldown lesson for a losing PERPS close, if it is a real loss.
    Returns dict(hours, until, count) when recorded, else None (scratch / not a loss)."""
    now = time.time() if now is None else float(now)
    try:
        pnl = float(pnl_usd)
        size = float(size_usd or 0.0)
    except Exception:
        return None
    if pnl >= 0 or abs(pnl) / max(size, 1e-9) < PERPS_COOLDOWN_MIN_LOSS_FRAC:
        return None
    side = str(side or "").upper()
    prior = 0
    mode = "LIVE" if str(mode or "PAPER").upper() == "LIVE" else "PAPER"
    for l in conn.execute("SELECT * FROM lessons WHERE sleeve='PERPS'").fetchall():
        if lesson_mode(l) != mode:
            continue
        pc = parse_perps_cooldown(l["check_rule"])
        if not pc or pc[0] != symbol or pc[1] != side:
            continue
        if 0 <= now - pc[3] <= PERPS_COOLDOWN_WINDOW_H * 3600.0:
            prior += 1
    count = prior + 1
    hours = PERPS_COOLDOWN_FIRST_H if count == 1 else PERPS_COOLDOWN_REPEAT_H
    until = now + hours * 3600.0
    until_txt = datetime.fromtimestamp(until, TZ).strftime("%Y-%m-%d %H:%M:%S UTC-6")
    lesson = ("Loss %.2f USD (%.2f%% of $%.2f) on %s %s (%s): %s %s cooldown for %.0fh until %s"
              " (qualifying loss #%d on this coin+direction in 24h); opposite direction unaffected"
              % (pnl, abs(pnl) / max(size, 1e-9) * 100.0, size, side, symbol, reason, side, symbol,
                 hours, until_txt, count))
    if mode == "LIVE":
        lesson = "[LIVE] " + lesson
    conn.execute("INSERT INTO lessons (created_at, sleeve, symbol, lesson, check_rule) VALUES (?,?,?,?,?)",
                 (ts(), "PERPS", symbol, lesson,
                  "perps_cooldown:%s:%s:%.0f:%.0f" % (symbol, side, until, now)))
    return {"hours": hours, "until": until, "count": count}


def perps_cooldown_block(conn, symbol, side, now=None, mode=None):
    """Active cooldown reason for (symbol, side), or None. side None -> not blocked here."""
    if not side:
        return None
    now = time.time() if now is None else float(now)
    side = str(side).upper()
    best = None
    if mode is None:
        mode = get_runtime_mode(conn)["mode"]
    mode = "LIVE" if str(mode).upper() == "LIVE" else "PAPER"
    for l in conn.execute("SELECT * FROM lessons WHERE sleeve='PERPS'").fetchall():
        if lesson_mode(l) != mode:
            continue
        pc = parse_perps_cooldown(l["check_rule"])
        if pc and pc[0] == symbol and pc[1] == side and pc[2] > now:
            if best is None or pc[2] > best[1]:
                best = (l["id"], pc[2])
    if best is None:
        return None
    left_min = (best[1] - now) / 60.0
    until_txt = datetime.fromtimestamp(best[1], TZ).strftime("%H:%M UTC-6")
    return "lesson #%d cooldown %s %s until %s (%.0f min left)" % (best[0], side, symbol, until_txt, left_min)


# ---------------------------------------------------------------- GB-96 independent LIVE loss streak
def live_loss_state(conn):
    try:
        r = conn.execute("SELECT consecutive_losses, pause_until FROM main.live_loss_streak WHERE id=1").fetchone()
    except sqlite3.OperationalError as ex:
        if "no such table" not in str(ex).lower():
            raise
        r = None
    return {"consecutive_losses": int(r[0] or 0) if r else 0, "pause_until": r[1] if r else None}


def apply_live_loss(conn, realized):
    import risk
    from datetime import timedelta
    conn.execute("CREATE TABLE IF NOT EXISTS live_loss_streak (id INTEGER PRIMARY KEY CHECK(id=1),"
                 " consecutive_losses INTEGER NOT NULL, pause_until TEXT)")
    st = live_loss_state(conn)
    cl = st["consecutive_losses"]
    pause = None
    if realized < 0:
        cl += 1
        if cl >= risk.CONSECUTIVE_LOSSES_PAUSE:
            pause = (now_local() + timedelta(minutes=risk.LOSS_PAUSE_MINUTES)).strftime("%Y-%m-%d %H:%M:%S UTC-6")
            cl = 0
    else:
        cl = 0
    conn.execute("INSERT INTO live_loss_streak (id, consecutive_losses, pause_until) VALUES (1,?,?)"
                 " ON CONFLICT(id) DO UPDATE SET consecutive_losses=excluded.consecutive_losses,"
                 " pause_until=COALESCE(excluded.pause_until, live_loss_streak.pause_until)", (cl, pause))
    return pause


def live_loss_pause_left(conn, now=None):
    pu = live_loss_state(conn)["pause_until"]
    if not pu:
        return 0.0, None
    try:
        end = datetime.strptime(str(pu)[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=TZ)
    except Exception:
        return 0.0, pu
    return max(0.0, (end - (now or now_local())).total_seconds()), pu


def remember_live_cancel(conn, coin, oid):
    if oid is None:
        return
    conn.execute("CREATE TABLE IF NOT EXISTS live_pending_cancels (oid INTEGER PRIMARY KEY, coin TEXT NOT NULL,"
                 " created_at TEXT, last_try REAL DEFAULT 0)")
    conn.execute("INSERT OR IGNORE INTO live_pending_cancels (oid, coin, created_at) VALUES (?,?,?)",
                 (int(oid), str(coin), ts()))


def pending_live_cancels(conn):
    try:
        return conn.execute("SELECT oid, coin, last_try FROM live_pending_cancels").fetchall()
    except sqlite3.OperationalError as ex:
        if "no such table" in str(ex).lower():
            return []
        raise


# ---------------------------------------------------------------- GB-17 PAPER faucet
PAPER_FAUCET_MIN_USD = 50.0
PAPER_FAUCET_MAX_USD = 5000.0
PAPER_FAUCET_REFILL_TARGET_USD = 1000.0


def paper_faucet_total(conn):
    if "paper_faucet_total_usd" not in _cols(conn, "desk_state"):
        return 0.0
    row = conn.execute("SELECT paper_faucet_total_usd FROM desk_state WHERE id=1").fetchone()
    try:
        return float(row[0] or 0.0) if row is not None else 0.0
    except Exception:
        return 0.0


def paper_faucet(conn, action, amount=None):
    """Credit simulated PAPER funds. Returns (http_code, payload).
    Strictly PAPER only. Tracks deposits in paper_faucet_total_usd so trading P&L stays honest.
    day_start_equity is raised by the same amount so the daily-loss guardrail measures trading only."""
    rm = get_runtime_mode(conn)
    if rm["mode"] != "PAPER" or float(rm["live_max_usd"] or 0.0) > 0.0:
        return 403, {"ok": False, "error": "Faucet is strictly disabled outside PAPER mode."}
    _add_col(conn, "desk_state", "paper_faucet_total_usd", "REAL DEFAULT 0")
    st = state(conn)
    eq = float(st["equity_usd"] or 0.0)
    act = str(action or "").strip().lower()
    if act == "add":
        if isinstance(amount, bool) or not isinstance(amount, (int, float)):
            return 400, {"ok": False, "error": "amount must be a number between $%.0f and $%.0f" % (
                PAPER_FAUCET_MIN_USD, PAPER_FAUCET_MAX_USD)}
        amt = float(amount)
        if amt != amt or amt < PAPER_FAUCET_MIN_USD or amt > PAPER_FAUCET_MAX_USD:
            return 400, {"ok": False, "error": "amount must be between $%.0f and $%.0f" % (
                PAPER_FAUCET_MIN_USD, PAPER_FAUCET_MAX_USD)}
    elif act == "refill_1000":
        if eq >= PAPER_FAUCET_REFILL_TARGET_USD:
            return 400, {"ok": False, "error": "PAPER equity is already $%.2f (>= $1,000); nothing to refill." % eq}
        amt = round(PAPER_FAUCET_REFILL_TARGET_USD - eq, 2)
        if amt <= 0:
            return 400, {"ok": False, "error": "Nothing to refill."}
    else:
        return 400, {"ok": False, "error": "action must be 'add' or 'refill_1000'"}
    total = paper_faucet_total(conn) + amt
    conn.execute("UPDATE desk_state SET equity_usd=COALESCE(equity_usd,0)+?,"
                 " day_start_equity=COALESCE(day_start_equity, equity_usd, 0)+?,"
                 " paper_faucet_total_usd=?, updated_at=? WHERE id=1", (amt, amt, total, ts()))
    notes = []
    # GB-23: PAPER faucet starts a fresh weekly-loss window (PAPER only; guarded above).
    paper_weekly_reset(conn, by="paper_faucet")
    notes.append("PAPER weekly-loss window restarted")
    # PAPER-only: lift loss locks so testing can continue after a top-up.
    st2 = state(conn)
    if st2["kill_switch"] and str(st2["kill_reason"] or "").startswith("daily loss"):
        conn.execute("UPDATE desk_state SET kill_switch=0, kill_reason=NULL, killed_at=NULL WHERE id=1")
        notes.append("daily-loss kill cleared")
    if is_entries_paused(conn, "PAPER"):
        last = conn.execute("SELECT kind, detail FROM events WHERE kind IN ('ENTRIES_PAUSED','ENTRIES_RESUMED')"
                            " ORDER BY id DESC LIMIT 1").fetchone()
        if last is not None and last["kind"] == "ENTRIES_PAUSED" and "weekly_limit" in str(last["detail"] or ""):
            set_scoped_entries_paused(conn, "PAPER", False, by="paper_faucet")
            notes.append("weekly-loss entries pause cleared")
    new_eq = float(state(conn)["equity_usd"] or 0.0)
    msg = "PAPER FAUCET: +$%.2f (total faucet: $%.2f) | equity $%.2f -> $%.2f%s" % (
        amt, total, eq, new_eq, (" | " + "; ".join(notes)) if notes else "")
    event(conn, "PAPER_FAUCET", msg)
    return 200, {"ok": True, "added_usd": round(amt, 2), "equity_usd": new_eq,
                 "paper_faucet_total_usd": round(total, 2), "notes": notes, "message": msg}


def prune_queue_messages(conn, keep_hours=24, max_rows=10000, min_keep=2000):
    """GB-26: keep queue_messages bounded.

    Deletes the oldest rows so that at most max_rows remain, but never deletes a row
    newer than keep_hours, never deletes any of the newest min_keep rows, and never
    deletes a row that some consumer cursor has not reached yet (id > last_id), so no
    active consumer misses a message. Row ids are AUTOINCREMENT, so cursors stay valid.
    Returns {"before": n, "deleted": n, "after": n}."""
    before = conn.execute("SELECT COUNT(*) FROM queue_messages").fetchone()[0]
    out = {"before": before, "deleted": 0, "after": before}
    if before <= min_keep:
        return out
    max_id = conn.execute("SELECT MAX(id) FROM queue_messages").fetchone()[0]
    # never touch the newest min_keep rows
    keep_floor = conn.execute("SELECT id FROM queue_messages ORDER BY id DESC LIMIT 1 OFFSET ?",
                              (min_keep - 1,)).fetchone()[0]
    limit_id = keep_floor  # delete only ids < limit_id
    # protect rows newer than keep_hours
    r = conn.execute("SELECT MIN(id) FROM queue_messages WHERE created_epoch >= ?",
                     (time.time() - keep_hours * 3600.0,)).fetchone()
    recent_floor = r[0] if r and r[0] is not None else (max_id + 1)
    # if rows are over the cap, the cap wins over the 24h rule (but min_keep still wins)
    if before > max_rows:
        cap_floor = conn.execute("SELECT id FROM queue_messages ORDER BY id DESC LIMIT 1 OFFSET ?",
                                 (max_rows - 1,)).fetchone()[0]
        cutoff = min(limit_id, max(recent_floor, cap_floor))
    else:
        cutoff = min(limit_id, recent_floor)
    # GB-41: the legacy shared CHIEF cursor was split into CHIEF_ALERTS / CHIEF_APPROVALS;
    # drop the orphaned row so its stale last_id cannot pin pruning.
    try:
        names = {r[0] for r in conn.execute("SELECT consumer FROM queue_cursors")}
        if "CHIEF" in names and "CHIEF_ALERTS" in names and "CHIEF_APPROVALS" in names:
            conn.execute("DELETE FROM queue_cursors WHERE consumer='CHIEF'")
    except sqlite3.Error:
        pass
    # protect unread messages of lagging consumers
    try:
        c = conn.execute("SELECT MIN(last_id) FROM queue_cursors").fetchone()[0]
        if c is not None:
            cutoff = min(cutoff, int(c) + 1)
    except sqlite3.Error:
        pass
    cur = conn.execute("DELETE FROM queue_messages WHERE id < ?", (cutoff,))
    out["deleted"] = cur.rowcount if cur.rowcount is not None and cur.rowcount >= 0 else 0
    out["after"] = conn.execute("SELECT COUNT(*) FROM queue_messages").fetchone()[0]
    return out


# ---------------------------------------------------------------- GB-71: fixed-bug loss exclusions
# Closed trades caused by already-fixed bugs / retired rules are marked in the dedicated table
# excluded_bug_positions (positions rows are never deleted or altered). Live PnL views, the
# scorecard, the equity curve and the weekly-loss window skip those ids. The equity shift applied
# when they were excluded is recorded in pnl_adjustments so ratio baselines can undo it.
FIXED_BUG_LEGACY_CUTOFF = "2026-12-23 17:21:00"


def _gb71_has_table(conn, name):
    try:
        return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None
    except Exception:
        return False


def excluded_bug_ids(conn):
    """Set of position ids excluded from live PnL (empty when the table does not exist)."""
    if not _gb71_has_table(conn, "excluded_bug_positions"):
        return set()
    return {int(r[0]) for r in conn.execute("SELECT position_id FROM excluded_bug_positions")}


def excluded_bug_clause(conn, col="id"):
    """SQL fragment (starting with ' AND ') that drops excluded positions; '' when none."""
    if not _gb71_has_table(conn, "excluded_bug_positions"):
        return ""
    return " AND %s NOT IN (SELECT position_id FROM excluded_bug_positions)" % col


def pnl_adjustment_total(conn):
    """Sum of equity shifts applied by PnL clean-ups (0 when none)."""
    if not _gb71_has_table(conn, "pnl_adjustments"):
        return 0.0
    row = conn.execute("SELECT COALESCE(SUM(amount_usd), 0) FROM pnl_adjustments").fetchone()
    return float(row[0] or 0.0)


def excluded_bug_summary(conn):
    """{'count', 'pnl_usd', 'by_category': {...}, 'equity_adjustment_usd'} for display/audit."""
    out = {"count": 0, "pnl_usd": 0.0, "by_category": {}, "equity_adjustment_usd": pnl_adjustment_total(conn)}
    if not _gb71_has_table(conn, "excluded_bug_positions"):
        return out
    for r in conn.execute("SELECT category, COUNT(*), COALESCE(SUM(pnl_usd), 0) FROM excluded_bug_positions GROUP BY category"):
        out["by_category"][r[0]] = {"count": int(r[1]), "pnl_usd": round(float(r[2] or 0.0), 4)}
        out["count"] += int(r[1])
        out["pnl_usd"] += float(r[2] or 0.0)
    out["pnl_usd"] = round(out["pnl_usd"], 4)
    return out


# GB-98c: user-selected Hyperliquid LIVE margin cap per position. NULL/0 = no additional cap.
def perp_position_cap(conn):
    import math
    have = {r[0] for r in conn.execute("SELECT name FROM pragma_table_info('desk_state')")}
    if "live_perp_max_margin_usd" not in have:
        return None
    row = conn.execute("SELECT live_perp_max_margin_usd FROM main.desk_state WHERE id=1").fetchone()
    if row is None or row[0] is None:
        return None
    try:
        v = float(row[0])
    except (TypeError, ValueError):
        return 0.0  # corrupt setting: fail closed
    if v == 0:
        return None
    return v if math.isfinite(v) and v > 0 else 0.0


def set_perp_position_cap(conn, value):
    have = {r[0] for r in conn.execute("SELECT name FROM pragma_table_info('desk_state')")}
    if "live_perp_max_margin_usd" not in have:
        try:
            conn.execute("ALTER TABLE desk_state ADD COLUMN live_perp_max_margin_usd REAL")
        except sqlite3.OperationalError:
            have = {r[0] for r in conn.execute("SELECT name FROM pragma_table_info('desk_state')")}
            if "live_perp_max_margin_usd" not in have:
                raise
    conn.execute("UPDATE desk_state SET live_perp_max_margin_usd=? WHERE id=1", (value,))
