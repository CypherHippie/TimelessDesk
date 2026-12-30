"""Isolated kill-switch benchmark. Uses a temporary SQLite DB, never db.sqlite."""
import os
import sys
import tempfile

BASE = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, BASE)
tmp = tempfile.mkdtemp(prefix="timeless_kill_test_")
os.environ["TIMELESS_DESK_DB"] = os.path.join(tmp, "test.sqlite")

import db  # noqa: E402
import killswitch  # noqa: E402

assert os.path.abspath(db.DB_PATH) != os.path.join(BASE, "db.sqlite")
db.init_db()
conn = db.connect()
now = db.ts()
for i, (sleeve, sym, side, px) in enumerate([("PERPS", "SOL", "LONG", 100.0), ("PERPS", "ETH", "SHORT", 2000.0),
                                            ("MEMES", "TESTMEME", "LONG", 0.001)]):
    conn.execute("INSERT INTO positions (opened_at, sleeve, symbol, side, entry_price, stop_price, size_usd, status,"
                 " last_price, remaining_frac, realized_usd, mode) VALUES (?,?,?,?,?,?,?,'OPEN',?,1.0,0,'PAPER')",
                 (now, sleeve, sym, side, px, px * 0.95, 100.0, px))
for i in range(2):
    conn.execute("INSERT INTO orders (created_at, sleeve, symbol, side, limit_price, size_usd, status, updated_at)"
                 " VALUES (?,?,?,?,?,?,'OPEN',?)", (now, "PERPS", "BTC", "LONG", 1.0, 10.0, now))
print("isolated test db:", db.DB_PATH)
print("before: open positions =", conn.execute("SELECT COUNT(*) FROM positions WHERE status='OPEN'").fetchone()[0],
      "| open orders =", conn.execute("SELECT COUNT(*) FROM orders WHERE status='OPEN'").fetchone()[0])
res = killswitch.trigger(conn, "benchmark test (/kill simulated)", fetch_prices=True)
st = db.state(conn)
print("after: kill_switch =", st["kill_switch"], "| reason =", st["kill_reason"])
print("after: open positions =", conn.execute("SELECT COUNT(*) FROM positions WHERE status='OPEN'").fetchone()[0],
      "| open orders =", conn.execute("SELECT COUNT(*) FROM orders WHERE status='OPEN'").fetchone()[0],
      "| cancelled orders =", conn.execute("SELECT COUNT(*) FROM orders WHERE status='CANCELLED'").fetchone()[0])
for r in conn.execute("SELECT id, sleeve, symbol, status, exit_reason, last_price FROM positions"):
    print("  position", tuple(r))
print("chief alert queued:", conn.execute("SELECT COUNT(*) FROM queue_messages WHERE topic='chief.alert'").fetchone()[0])
print("KILL SWITCH ELAPSED: %.1f ms (deadline 3000 ms) -> %s" % (res["elapsed_ms"], "PASS" if res["within_deadline"] else "FAIL"))
