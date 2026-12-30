"""GB-66 unit tests: macro/financial + world/geopolitical news feeds, strict shock patterns,
category tagging, balanced headline output, fail-open behaviour, dashboard tag rendering."""
import os
import sys
from datetime import datetime, timezone

import pytest

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if BASE not in sys.path:
    sys.path.insert(0, BASE)

import fundamentals
import dashboard

NOW = datetime(2026, 12, 25, 23, 40, 0, tzinfo=timezone.utc).timestamp()
COINS = ("BTC", "ETH", "SOL", "XRP", "DOGE", "TAO", "HYPE", "poly-btc-15m-up")


def _headline(title, source, category, age_min=5.0):
    coins = fundamentals.tag_coins(title)
    is_shock, term, scope = fundamentals.detect_shock(title, coins)
    ts = NOW - age_min * 60
    return {
        "title": title, "source": source, "link": "https://example.com/x",
        "published_ts": ts, "published_cst": fundamentals._fmt_cst(ts),
        "category": category, "coins": coins,
        "tags": fundamentals.build_tags(title, coins, category),
        "is_shock": is_shock, "shock_term": term, "shock_scope": scope,
    }


def _rss(titles, pub="Fri, 25 Dec 2026 23:35:00 GMT"):
    items = "".join("<item><title>%s</title><link>https://example.com/%d</link><pubDate>%s</pubDate></item>"
                    % (t, i, pub) for i, t in enumerate(titles))
    return ('<?xml version="1.0"?><rss version="2.0"><channel><title>t</title>%s</channel></rss>' % items).encode()


# ------------------------------------------------------------------ feeds & categories
def test_feed_list_has_crypto_macro_world_categories():
    feeds = [fundamentals.feed_category(f) for f in fundamentals.RSS_FEEDS]
    assert len(feeds) == 8
    cats = [c for _, _, c in feeds]
    assert cats.count("CRYPTO") == 4
    assert cats.count("MACRO") == 3
    assert cats.count("WORLD") == 1
    names = [n for n, _, _ in feeds]
    for n in ("Cointelegraph", "Decrypt", "CryptoSlate", "CoinDesk", "Federal Reserve", "BBC World"):
        assert n in names
    # legacy 2-tuples still work
    assert fundamentals.feed_category(("CoinDesk", "https://x")) == ("CoinDesk", "https://x", "CRYPTO")


def test_parse_sets_category_and_tags():
    items = fundamentals.parse_rss_xml(_rss(["Fed officials discuss inflation outlook"]), "Federal Reserve", now_ts=NOW)
    assert items[0]["category"] == "MACRO"
    assert "MACRO" in items[0]["tags"]
    items = fundamentals.parse_rss_xml(_rss(["Ceasefire brings uneasy Christmas calm for Ukrainians"]), "BBC World", now_ts=NOW)
    assert items[0]["category"] == "WORLD"
    assert "GEO" in items[0]["tags"]
    items = fundamentals.parse_rss_xml(_rss(["Bitcoin rallies 3% as traders eye ETF inflows"]), "CoinDesk", now_ts=NOW)
    assert items[0]["category"] == "CRYPTO"
    assert "BTC" in items[0]["tags"]
    assert "MACRO" not in items[0]["tags"]
    # explicit category overrides source lookup
    items = fundamentals.parse_rss_xml(_rss(["Some headline"]), "Unknown", now_ts=NOW, category="WORLD")
    assert items[0]["category"] == "WORLD"


def test_macro_and_geo_tags_do_not_change_coin_scope():
    h = _headline("Solana network halt freezes block production", "CNBC Top News", "MACRO")
    assert h["coins"] == ["SOL"]
    assert "MACRO" in h["tags"]
    assert h["shock_scope"] == "COIN"


# ------------------------------------------------------------------ macro shocks
MACRO_SHOCKS = (
    "Fed announces emergency rate cut after market turmoil",
    "Regional lender seized by FDIC, deposits to be protected",
    "Circuit breaker triggered as S&P 500 plunges 7%",
    "White House announces sweeping new tariffs on all imports",
)


@pytest.mark.parametrize("title", MACRO_SHOCKS)
def test_macro_shock_blocks_all_coins(title, monkeypatch):
    monkeypatch.setenv("FUNDAMENTALS_NEWS_GUARD", "1")
    h = _headline(title, "CNBC Top News", "MACRO", age_min=5)
    assert h["is_shock"] is True, title
    assert h["shock_scope"] == "MARKET"
    for coin in COINS:
        g = fundamentals.check_entry_guard(coin, now_ts=NOW, headlines=[h])
        assert g["blocked"] is True, (title, coin)
        assert g["kind"] == "NEWS_SHOCK"
    # expires after 45 minutes
    g = fundamentals.check_entry_guard("BTC", now_ts=NOW + 46 * 60, headlines=[h])
    assert g["blocked"] is False


# ------------------------------------------------------------------ geopolitical shocks
GEO_SHOCKS = (
    "Missile strike hits major oil terminal, prices jump",
    "Country X declares war on neighbour after border clash",
    "Strait of Hormuz blocked as tankers turn back",
)


@pytest.mark.parametrize("title", GEO_SHOCKS)
def test_geo_shock_blocks_all_coins(title, monkeypatch):
    monkeypatch.setenv("FUNDAMENTALS_NEWS_GUARD", "1")
    h = _headline(title, "BBC World", "WORLD", age_min=10)
    assert h["is_shock"] is True, title
    assert h["shock_scope"] == "MARKET"
    for coin in COINS:
        g = fundamentals.check_entry_guard(coin, now_ts=NOW, headlines=[h])
        assert g["blocked"] is True, (title, coin)
        assert g["kind"] == "NEWS_SHOCK"
    g = fundamentals.check_entry_guard("ETH", now_ts=NOW + 50 * 60, headlines=[h])
    assert g["blocked"] is False


def test_other_listed_shock_phrases_trigger():
    for t in ("Fed makes emergency rate hike", "Unscheduled Fed meeting called", "Trading halted on NYSE",
              "Trading halted on Nasdaq", "Bank failure sparks contagion fears", "Depositors fear bank run",
              "Sovereign default looms", "U.S. defaults on debt", "Emergency tariffs imposed",
              "Tariff shock hits markets", "Airstrikes hit capital", "Nation launches missile strikes",
              "Nuclear threat escalates", "Oil supply cut off", "Major cyberattack on Treasury systems"):
        assert fundamentals.detect_shock(t)[0] is True, t
        assert fundamentals.detect_shock(t)[2] == "MARKET", t


# ------------------------------------------------------------------ routine news must NOT trigger
ROUTINE = (
    "Fed officials discuss inflation outlook",
    "Stocks edge higher in holiday trading",
    "Analysts debate tariff impact on retail",
    "Federal Reserve issues FOMC statement",
    "Stocks close higher in shortened session, fueling hopes for Santa Claus rally into year-end",
    "Russia launches missile attack on Kyiv after Christmas ceasefire expires",
    "Finland says object it shot down earlier this week was likely a Russian cruise missile",
    "'The silence frightens us': Ceasefire brings uneasy Christmas calm for Ukrainians",
    "Why talk of US military action against Cuba is growing",
    "At least 19 people killed in suicide bombing at Pakistan funeral",
    "Is the stock market open on Christmas? Will the post office deliver mail?",
    "Bank runs a holiday promotion for savers",
    "Core inflation accelerated to a three-year high, Fed's preferred measure shows",
    "U.S., China extend trade truce by six months as Trump weighs AI chip export bill",
)


@pytest.mark.parametrize("title", ROUTINE)
def test_routine_macro_world_headlines_do_not_trigger(title, monkeypatch):
    monkeypatch.setenv("FUNDAMENTALS_NEWS_GUARD", "1")
    h = _headline(title, "BBC World", "WORLD", age_min=3)
    assert h["is_shock"] is False, title
    g = fundamentals.check_entry_guard("BTC", now_ts=NOW, headlines=[h])
    assert g["blocked"] is False


def test_snapshot_guard_clear_on_routine_news(tmp_path, monkeypatch):
    import json
    cache = tmp_path / "c.json"
    heads = [_headline(t, "BBC World", "WORLD") for t in ROUTINE]
    cache.write_text(json.dumps({"updated_at": NOW, "feeds_ok": [], "feeds_failed": [], "headlines": heads}))
    monkeypatch.setenv("TIMELESS_FUNDAMENTALS_CACHE", str(cache))
    monkeypatch.setattr(fundamentals, "_MEM_CACHE", None)
    snap = fundamentals.get_fundamentals_snapshot(now_ts=NOW, allow_network=False)
    assert snap["guard_status"] == "CLEAR"
    assert snap["shock_count"] == 0


# ------------------------------------------------------------------ balanced output
def test_balanced_headline_output_mixes_categories(tmp_path, monkeypatch):
    import json
    heads = []
    # 30 very fresh crypto headlines would otherwise crowd out macro/world
    for i in range(30):
        heads.append(_headline("Crypto story number %d" % i, "CoinDesk", "CRYPTO", age_min=1 + i * 0.1))
    for i in range(10):
        heads.append(_headline("Macro story number %d" % i, "CNBC Economy", "MACRO", age_min=60 + i))
    for i in range(10):
        heads.append(_headline("World story number %d" % i, "BBC World", "WORLD", age_min=120 + i))
    heads.sort(key=lambda h: h["published_ts"], reverse=True)
    cache = tmp_path / "c.json"
    cache.write_text(json.dumps({"updated_at": NOW, "feeds_ok": [f[0] for f in fundamentals.RSS_FEEDS],
                                 "feeds_failed": [], "headlines": heads}))
    monkeypatch.setenv("TIMELESS_FUNDAMENTALS_CACHE", str(cache))
    monkeypatch.setattr(fundamentals, "_MEM_CACHE", None)
    snap = fundamentals.get_fundamentals_snapshot(now_ts=NOW, allow_network=False)
    out = snap["headlines"]
    assert len(out) == 16
    counts = snap["headline_counts"]
    assert counts["MACRO"] >= 5 and counts["WORLD"] >= 5 and counts["CRYPTO"] >= 5
    ts = [h["published_ts"] for h in out]
    assert ts == sorted(ts, reverse=True)
    for h in out:
        assert h["category"] in ("CRYPTO", "MACRO", "WORLD")
        assert isinstance(h["tags"], list) and h["tags"]
    assert snap["feeds_total"] == 8
    assert len(snap["feeds_by_category"]["MACRO"]) == 3


def test_refresh_keeps_per_category_and_fails_open_per_feed(tmp_path, monkeypatch):
    monkeypatch.setenv("TIMELESS_FUNDAMENTALS_CACHE", str(tmp_path / "c.json"))
    monkeypatch.setattr(fundamentals, "_MEM_CACHE", None)

    class _Resp:
        def __init__(self, data): self.data = data
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self): return self.data

    def fake_urlopen(req, timeout=None):
        url = req.full_url if hasattr(req, "full_url") else str(req)
        if "federalreserve" in url:
            raise OSError("timeout")
        if "bbci" in url:
            return _Resp(b"<rss><broken")
        if "cnbc" in url:
            return _Resp(_rss(["Macro headline %d" % i for i in range(30)]))
        return _Resp(_rss(["Crypto headline %s %d" % (url[-12:], i) for i in range(30)]))

    monkeypatch.setattr(fundamentals.urllib.request, "urlopen", fake_urlopen)
    res = fundamentals.refresh_news_cache(force=True)
    assert "Federal Reserve" in res["feeds_failed"]
    assert "BBC World" in res["feeds_failed"]
    from collections import Counter
    c = Counter(h["category"] for h in res["headlines"])
    assert c["MACRO"] == fundamentals.MAX_PER_CATEGORY_CACHE
    assert c["CRYPTO"] == fundamentals.MAX_PER_CATEGORY_CACHE
    ts = [h["published_ts"] for h in res["headlines"]]
    assert ts == sorted(ts, reverse=True)
    # guard still evaluates (fail-open) 
    assert fundamentals.check_entry_guard("BTC", now_ts=NOW)["blocked"] is False


def test_shock_outside_display_subset_still_sets_guard(tmp_path, monkeypatch):
    import json
    heads = [_headline("Crypto story %d" % i, "CoinDesk", "CRYPTO", age_min=1) for i in range(15)]
    heads += [_headline("World story %d" % i, "BBC World", "WORLD", age_min=2) for i in range(15)]
    heads.append(_headline("Circuit breaker triggered on Wall Street", "CNBC Top News", "MACRO", age_min=3))
    cache = tmp_path / "c.json"
    cache.write_text(json.dumps({"updated_at": NOW, "feeds_ok": [], "feeds_failed": [], "headlines": heads}))
    monkeypatch.setenv("TIMELESS_FUNDAMENTALS_CACHE", str(cache))
    monkeypatch.setattr(fundamentals, "_MEM_CACHE", None)
    snap = fundamentals.get_fundamentals_snapshot(now_ts=NOW, allow_network=False)
    assert snap["guard_status"] == "NEWS_SHOCK"
    assert snap["shock_count"] == 1


# ------------------------------------------------------------------ dashboard rendering
def test_dashboard_renders_category_and_macro_geo_tags():
    html = dashboard.HTML
    assert "LIVE NEWS &amp; SHOCK FEED · CRYPTO · MACRO · WORLD" in html
    assert "n.tags" in html
    assert "i46-ctag.macro" in html
    assert "i46-ctag.geo" in html
    assert "n.category" in html
