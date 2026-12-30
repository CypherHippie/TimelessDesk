"""Dashboard latency upgrade: gzip, short /api/state cache, skipped redraws, smarter polling."""
import gzip
import json
import os
import sys
import threading
import time
import urllib.request
from http.server import ThreadingHTTPServer

import pytest

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

import dashboard


@pytest.fixture
def server():
    dashboard.invalidate_state_cache()
    srv = ThreadingHTTPServer(("127.0.0.1", 0), dashboard.Handler)
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    try:
        yield srv
    finally:
        srv.shutdown()
        srv.server_close()
        dashboard.invalidate_state_cache()


def _get(srv, path, gzip_ok=False):
    port = srv.server_address[1]
    req = urllib.request.Request("http://127.0.0.1:%d%s" % (port, path))
    if gzip_ok:
        req.add_header("Accept-Encoding", "gzip")
    t0 = time.perf_counter()
    with urllib.request.urlopen(req, timeout=30) as resp:
        body = resp.read()
        headers = {k.lower(): v for k, v in resp.headers.items()}
        status = resp.status
    return status, body, headers, (time.perf_counter() - t0) * 1000


def test_state_and_intel_gzip_when_requested(server):
    st, raw, hdr, _ = _get(server, "/api/state", gzip_ok=False)
    assert st == 200
    assert hdr.get("content-encoding") is None
    parsed = json.loads(raw)
    assert isinstance(parsed, dict)
    assert "desk_state" in parsed

    st, gz, hdr, _ = _get(server, "/api/state", gzip_ok=True)
    assert st == 200
    assert hdr.get("content-encoding") == "gzip"
    assert "accept-encoding" in (hdr.get("vary") or "").lower()
    decoded = gzip.decompress(gz)
    assert json.loads(decoded)["desk_state"]["mode"] == parsed["desk_state"]["mode"]
    assert len(gz) < len(raw)
    assert len(gz) < len(decoded) * 0.5

    st, iraw, ihdr, _ = _get(server, "/api/intel", gzip_ok=False)
    assert st == 200
    assert ihdr.get("content-encoding") is None
    json.loads(iraw)
    st, igz, ihdr, _ = _get(server, "/api/intel", gzip_ok=True)
    assert st == 200
    assert ihdr.get("content-encoding") == "gzip"
    assert json.loads(gzip.decompress(igz)) == json.loads(iraw) or isinstance(json.loads(gzip.decompress(igz)), dict)
    assert len(igz) < len(iraw)


def test_gzip_q_zero_is_not_compressed(server):
    port = server.server_address[1]
    req = urllib.request.Request("http://127.0.0.1:%d/api/state" % port)
    req.add_header("Accept-Encoding", "gzip;q=0")
    with urllib.request.urlopen(req, timeout=30) as resp:
        body = resp.read()
        assert resp.headers.get("Content-Encoding") is None
    json.loads(body)


def test_state_cache_reuses_build_within_ttl(server, monkeypatch):
    dashboard.invalidate_state_cache()
    calls = {"n": 0}
    real = dashboard.build_state

    def counted():
        calls["n"] += 1
        return real()

    monkeypatch.setattr(dashboard, "build_state", counted)
    _get(server, "/api/state")
    _get(server, "/api/state")
    _get(server, "/api/state", gzip_ok=True)
    assert calls["n"] == 1

    time.sleep(dashboard.STATE_CACHE_TTL + 0.15)
    _get(server, "/api/state")
    assert calls["n"] == 2


def test_state_cache_collapses_concurrent_polls(server, monkeypatch):
    dashboard.invalidate_state_cache()
    calls = {"n": 0}
    real = dashboard.build_state
    lock = threading.Lock()

    def counted():
        with lock:
            calls["n"] += 1
        time.sleep(0.05)
        return real()

    monkeypatch.setattr(dashboard, "build_state", counted)
    errors = []

    def worker():
        try:
            st, body, _, _ = _get(server, "/api/state")
            assert st == 200
            json.loads(body)
        except Exception as e:
            errors.append(e)

    threads = [threading.Thread(target=worker) for _ in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    assert calls["n"] == 1


def test_cache_ttl_is_short():
    assert 1.0 <= dashboard.STATE_CACHE_TTL <= 1.5


def test_preserved_ui_features():
    html = dashboard.HTML
    for needle in [
        "SETTLE</button>",
        "Settle this PAPER Polymarket position",
        "Settle this PAPER Perps position",
        "data-stl",
        "stl52",
        "/api/paper_settle",
        "pa64Badge",
        "poly_alignment",
        'id="i46FundBay"',
        'id="i46Fund"',
        "FUNDAMENTALS",
        "function renderKillFeed",
        "kfFilters",
        "gb53Soak",
        "header_tickers",
        "CONFIRM?",
    ]:
        assert needle in html, needle


def test_skip_unchanged_heavy_panels():
    html = dashboard.HTML
    assert "function panelDataUnchanged" in html
    for name in ["brief", "scorecard", "equity", "closed", "guardrails", "heartbeats", "fundamentals"]:
        assert 'panelDataUnchanged("%s"' % name in html, name


def test_smarter_polling_pauses_when_hidden():
    html = dashboard.HTML
    assert "STATE_POLL_MS=2000" in html or "STATE_POLL_MS=1500" in html
    assert "visibilitychange" in html
    assert "document.hidden" in html
    assert "setInterval(refresh,1000)" not in html
    assert "startStatePoll" in html
    assert "stopStatePoll" in html


def test_home_still_ok(server):
    st, body, hdr, _ = _get(server, "/")
    assert st == 200
    assert b"Timeless" in body or b"dashboard" in body.lower() or len(body) > 1000
