"""GB-65: Fundamental Data & Event-Guard layer for Timeless Desk.

1. Official Macro Event Calendar Guard (US FOMC, CPI, NFP — 2027 schedule)
   Verified primary sources:
   - Federal Reserve Board FOMC tentative 2027 schedule (released Sept 5, 2025):
     https://www.federalreserve.gov/newsevents/pressreleases/monetary20250905a.htm
     (Policy statement at 2:00 PM ET on second day of each meeting)
   - U.S. Bureau of Labor Statistics CPI release schedule:
     https://www.bls.gov/schedule/news_release/cpi.htm
     (8:30 AM ET)
   - U.S. Bureau of Labor Statistics Employment Situation (NFP) release schedule:
     https://www.bls.gov/schedule/news_release/empsit.htm
     (8:30 AM ET)

2. Live News & Shock Feed (free public RSS feeds, zero API keys, stdlib XML)
   - CRYPTO: Cointelegraph, Decrypt, CryptoSlate, CoinDesk
   - MACRO:  CNBC Top News, CNBC Economy, Federal Reserve press releases
   - WORLD:  BBC World News
   - GB-66: strict macro/financial + geopolitical shock patterns (MARKET-wide 45-min pause),
     MACRO / GEO headline tags, and a category-balanced headline list
   - Cached in memory and journal/fundamentals_cache.json (5-minute TTL)
   - Strictly fail-open: any network, DNS, timeout, or XML error never blocks trading
     or breaks any agent / dashboard endpoint.
"""
import email.utils
import html
import json
import os
import re
import threading
import time
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone

BASE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_CACHE_PATH = os.path.join(BASE, "journal", "fundamentals_cache.json")
CST = timezone(timedelta(hours=-6))  # America/Mexico_City (fixed UTC-6)

NEWS_REFRESH_SEC = 300.0
RSS_TIMEOUT_SEC = 5.0
MAX_HEADLINES_CACHE = 45
MAX_HEADLINES_SNAPSHOT = 16
USER_AGENT = "TimelessDesk/1.0 (+local)"

# Verified public RSS feeds: (name, url, category). All 8 returned HTTP 200 valid RSS XML
# within 5s on BOTH the box and the Windows PC on 2026-12-25.
# (MarketWatch Top Stories also works but is mostly personal-finance columns, and
#  MarketWatch MarketPulse was stale, so CNBC Economy is used for US macro instead.)
RSS_FEEDS = (
    ("Cointelegraph", "https://cointelegraph.com/rss", "CRYPTO"),
    ("Decrypt", "https://decrypt.co/feed", "CRYPTO"),
    ("CryptoSlate", "https://cryptoslate.com/feed/", "CRYPTO"),
    ("CoinDesk", "https://www.coindesk.com/arc/outboundfeeds/rss/", "CRYPTO"),
    ("CNBC Top News", "https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id=100003114", "MACRO"),
    ("CNBC Economy", "https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id=20910258", "MACRO"),
    ("Federal Reserve", "https://www.federalreserve.gov/feeds/press_all.xml", "MACRO"),
    ("BBC World", "https://feeds.bbci.co.uk/news/world/rss.xml", "WORLD"),
)
CATEGORIES = ("CRYPTO", "MACRO", "WORLD")
SOURCE_CATEGORIES = {f[0]: f[2] for f in RSS_FEEDS}
MAX_PER_CATEGORY_CACHE = 15

# Verified official 2027 (+ Jan 2028 FOMC) high-impact US macro releases (UTC ISO-8601, sorted)
# US DST 2027: EDT (UTC-4) from 2027-03-14 to 2027-11-07; EST (UTC-5) otherwise.
MACRO_EVENTS = (
    {"utc": "2027-01-08T13:30:00Z", "event_type": "NFP",  "title": "US NFP Jobs Report (Dec 2026 data)", "impact": "HIGH"},
    {"utc": "2027-01-13T13:30:00Z", "event_type": "CPI",  "title": "US CPI (Dec 2026 data)",             "impact": "HIGH"},
    {"utc": "2027-01-27T19:00:00Z", "event_type": "FOMC", "title": "FOMC Rate Decision (Jan 2027)",      "impact": "HIGH"},
    {"utc": "2027-02-05T13:30:00Z", "event_type": "NFP",  "title": "US NFP Jobs Report (Jan 2027 data)", "impact": "HIGH"},
    {"utc": "2027-02-11T13:30:00Z", "event_type": "CPI",  "title": "US CPI (Jan 2027 data)",             "impact": "HIGH"},
    {"utc": "2027-03-05T13:30:00Z", "event_type": "NFP",  "title": "US NFP Jobs Report (Feb 2027 data)", "impact": "HIGH"},
    {"utc": "2027-03-10T13:30:00Z", "event_type": "CPI",  "title": "US CPI (Feb 2027 data)",             "impact": "HIGH"},
    {"utc": "2027-03-17T18:00:00Z", "event_type": "FOMC", "title": "FOMC Rate Decision (Mar 2027)",      "impact": "HIGH"},
    {"utc": "2027-04-02T12:30:00Z", "event_type": "NFP",  "title": "US NFP Jobs Report (Mar 2027 data)", "impact": "HIGH"},
    {"utc": "2027-04-13T12:30:00Z", "event_type": "CPI",  "title": "US CPI (Mar 2027 data)",             "impact": "HIGH"},
    {"utc": "2027-04-28T18:00:00Z", "event_type": "FOMC", "title": "FOMC Rate Decision (Apr 2027)",      "impact": "HIGH"},
    {"utc": "2027-05-07T12:30:00Z", "event_type": "NFP",  "title": "US NFP Jobs Report (Apr 2027 data)", "impact": "HIGH"},
    {"utc": "2027-05-12T12:30:00Z", "event_type": "CPI",  "title": "US CPI (Apr 2027 data)",             "impact": "HIGH"},
    {"utc": "2027-06-04T12:30:00Z", "event_type": "NFP",  "title": "US NFP Jobs Report (May 2027 data)", "impact": "HIGH"},
    {"utc": "2027-06-09T18:00:00Z", "event_type": "FOMC", "title": "FOMC Rate Decision (Jun 2027)",      "impact": "HIGH"},
    {"utc": "2027-06-10T12:30:00Z", "event_type": "CPI",  "title": "US CPI (May 2027 data)",             "impact": "HIGH"},
    {"utc": "2027-07-02T12:30:00Z", "event_type": "NFP",  "title": "US NFP Jobs Report (Jun 2027 data)", "impact": "HIGH"},
    {"utc": "2027-07-14T12:30:00Z", "event_type": "CPI",  "title": "US CPI (Jun 2027 data)",             "impact": "HIGH"},
    {"utc": "2027-07-28T18:00:00Z", "event_type": "FOMC", "title": "FOMC Rate Decision (Jul 2027)",      "impact": "HIGH"},
    {"utc": "2027-08-06T12:30:00Z", "event_type": "NFP",  "title": "US NFP Jobs Report (Jul 2027 data)", "impact": "HIGH"},
    {"utc": "2027-08-11T12:30:00Z", "event_type": "CPI",  "title": "US CPI (Jul 2027 data)",             "impact": "HIGH"},
    {"utc": "2027-09-03T12:30:00Z", "event_type": "NFP",  "title": "US NFP Jobs Report (Aug 2027 data)", "impact": "HIGH"},
    {"utc": "2027-09-14T12:30:00Z", "event_type": "CPI",  "title": "US CPI (Aug 2027 data)",             "impact": "HIGH"},
    {"utc": "2027-09-15T18:00:00Z", "event_type": "FOMC", "title": "FOMC Rate Decision (Sep 2027)",      "impact": "HIGH"},
    {"utc": "2027-10-08T12:30:00Z", "event_type": "NFP",  "title": "US NFP Jobs Report (Sep 2027 data)", "impact": "HIGH"},
    {"utc": "2027-10-14T12:30:00Z", "event_type": "CPI",  "title": "US CPI (Sep 2027 data)",             "impact": "HIGH"},
    {"utc": "2027-10-27T18:00:00Z", "event_type": "FOMC", "title": "FOMC Rate Decision (Oct 2027)",      "impact": "HIGH"},
    {"utc": "2027-11-05T12:30:00Z", "event_type": "NFP",  "title": "US NFP Jobs Report (Oct 2027 data)", "impact": "HIGH"},
    {"utc": "2027-11-10T13:30:00Z", "event_type": "CPI",  "title": "US CPI (Oct 2027 data)",             "impact": "HIGH"},
    {"utc": "2027-12-03T13:30:00Z", "event_type": "NFP",  "title": "US NFP Jobs Report (Nov 2027 data)", "impact": "HIGH"},
    {"utc": "2027-12-08T19:00:00Z", "event_type": "FOMC", "title": "FOMC Rate Decision (Dec 2027)",      "impact": "HIGH"},
    {"utc": "2027-12-10T13:30:00Z", "event_type": "CPI",  "title": "US CPI (Nov 2027 data)",             "impact": "HIGH"},
    {"utc": "2028-01-26T19:00:00Z", "event_type": "FOMC", "title": "FOMC Rate Decision (Jan 2028)",      "impact": "HIGH"},
)

COIN_PATTERNS = (
    ("BTC",  re.compile(r"\b(?:btc|bitcoin)\b", re.IGNORECASE)),
    ("ETH",  re.compile(r"\b(?:eth|ethereum|ether)\b", re.IGNORECASE)),
    ("SOL",  re.compile(r"\b(?:sol|solana)\b", re.IGNORECASE)),
    ("XRP",  re.compile(r"\b(?:xrp|ripple)\b", re.IGNORECASE)),
    ("DOGE", re.compile(r"\b(?:doge|dogecoin)\b", re.IGNORECASE)),
    ("HYPE", re.compile(r"\b(?:hype|hyperliquid)\b", re.IGNORECASE)),
    ("TAO",  re.compile(r"\b(?:tao|bittensor)\b", re.IGNORECASE)),
    ("SUI",  re.compile(r"\b(?:sui)\b", re.IGNORECASE)),
    ("WIF",  re.compile(r"\b(?:wif|dogwifhat)\b", re.IGNORECASE)),
)

# Strict low-false-positive word-boundary patterns for genuine market/coin shocks
MARKET_SHOCK_PATTERNS = (
    ("exchange hack",        re.compile(r"\bexchange\s+hack(?:ed)?\b", re.IGNORECASE)),
    ("flash crash",          re.compile(r"\bflash\s+crash(?:es|ed)?\b", re.IGNORECASE)),
    ("usdt depeg",           re.compile(r"\busdt\s+de-?peg(?:s|ged|ging)?\b", re.IGNORECASE)),
    ("usdc depeg",           re.compile(r"\busdc\s+de-?peg(?:s|ged|ging)?\b", re.IGNORECASE)),
    ("emergency rate",       re.compile(r"\bemergency\s+rate\b", re.IGNORECASE)),
    ("sec sues",             re.compile(r"\bsec\s+sues\b", re.IGNORECASE)),
    ("sec lawsuit",          re.compile(r"\bsec\s+lawsuit\b", re.IGNORECASE)),
    ("binance halted",       re.compile(r"\bbinance\s+(?:halted|halts\s+trading|suspends\s+withdrawals)\b", re.IGNORECASE)),
    ("coinbase outage",      re.compile(r"\bcoinbase\s+(?:outage|halted|down)\b", re.IGNORECASE)),
    ("hyperliquid outage",   re.compile(r"\bhyperliquid\s+(?:outage|halted|down)\b", re.IGNORECASE)),
    ("hyperliquid exploit",  re.compile(r"\bhyperliquid\s+(?:exploit|hack(?:ed)?)\b", re.IGNORECASE)),
    ("insolvency",           re.compile(r"\binsolvency\b", re.IGNORECASE)),
    ("files for bankruptcy", re.compile(r"\bfiles\s+for\s+bankruptcy\b", re.IGNORECASE)),
    ("trading halted",       re.compile(r"\btrading\s+halted\b", re.IGNORECASE)),
)

# GB-66: strict macro/financial + geopolitical shock patterns. A match pauses NEW entries
# MARKET-wide for 45 minutes. Deliberately narrow so routine commentary, opinion pieces,
# scheduled Fed statements, and ongoing-war updates do not trigger.
MACRO_SHOCK_PATTERNS = (
    ("emergency rate cut",        re.compile(r"\bemergency\s+rate\s+cuts?\b", re.IGNORECASE)),
    ("emergency rate hike",       re.compile(r"\bemergency\s+rate\s+(?:hikes?|increases?)\b", re.IGNORECASE)),
    ("unscheduled fed",           re.compile(r"\bunscheduled\s+(?:fed|fomc)\b", re.IGNORECASE)),
    ("circuit breaker triggered", re.compile(r"\bcircuit\s+breakers?\s+(?:is\s+|are\s+|was\s+|were\s+)?triggered\b", re.IGNORECASE)),
    ("trading halted on nyse",    re.compile(r"\btrading\s+(?:is\s+|was\s+)?halted\s+on\s+(?:the\s+)?nyse\b", re.IGNORECASE)),
    ("trading halted on nasdaq",  re.compile(r"\btrading\s+(?:is\s+|was\s+)?halted\s+on\s+(?:the\s+)?nasdaq\b", re.IGNORECASE)),
    ("bank failure",              re.compile(r"\bbank\s+failures?\b", re.IGNORECASE)),
    ("seized by fdic",            re.compile(r"\bseized\s+by\s+(?:the\s+)?fdic\b", re.IGNORECASE)),
    # singular "bank run" / "bank runs spread|begin|..." — avoids "Bank runs a promotion" (verb)
    ("bank run",                  re.compile(r"\bbank\s+run\b|\bbank\s+runs\s+(?:spread|begin|started|hit|feared|fears|on\s+(?:major|big|large))\b", re.IGNORECASE)),
    ("sovereign default",         re.compile(r"\bsovereign\s+defaults?\b", re.IGNORECASE)),
    ("u.s. defaults",             re.compile(r"\b(?:u\.s\.|us|united\s+states)\s+defaults\b", re.IGNORECASE)),
    ("emergency tariffs",         re.compile(r"\bemergency\s+tariffs?\b", re.IGNORECASE)),
    ("sweeping new tariffs",      re.compile(r"\bsweeping\s+(?:new\s+)?tariffs?\b", re.IGNORECASE)),
    ("tariff shock",              re.compile(r"\btariff\s+shock\b", re.IGNORECASE)),
)

GEO_SHOCK_PATTERNS = (
    ("missile strike",            re.compile(r"\bmissile\s+strikes?\b", re.IGNORECASE)),
    ("airstrike hit",             re.compile(r"\bair\s?strikes?\s+hits?\b", re.IGNORECASE)),
    ("launches missile/air strike", re.compile(r"\blaunch(?:es|ed)?\s+(?:missile|air)\s?strikes?\b", re.IGNORECASE)),
    ("declares war",              re.compile(r"\bdeclares?\s+war\b", re.IGNORECASE)),
    ("nuclear alert/strike/threat", re.compile(r"\bnuclear\s+(?:alert|strike|threat)\b", re.IGNORECASE)),
    ("strait of hormuz closed/blocked/attack", re.compile(r"\bstrait\s+of\s+hormuz\s+(?:closed|blocked|attack(?:ed)?)\b", re.IGNORECASE)),
    ("oil supply halt/shock",     re.compile(r"\boil\s+supply\s+(?:halt(?:ed)?|shock|cut\s+off)\b", re.IGNORECASE)),
    ("major cyberattack on financial core", re.compile(r"\bmajor\s+cyber-?attack\s+on\s+(?:the\s+)?(?:fed|federal\s+reserve|treasury|nyse|swift)\b", re.IGNORECASE)),
)

# GB-66 headline tags (display only; never change shock scope)
MACRO_TAG_RE = re.compile(
    r"\b(?:fed|federal\s+reserve|fomc|powell|inflation|cpi|pce|tariffs?|interest\s+rates?|rate\s+(?:cut|hike)s?|"
    r"treasury|yields?|jobs\s+report|payrolls?|unemployment|gdp|recession|economy|economic|stocks?|wall\s+street|"
    r"s&p|nasdaq|dow|central\s+bank|ecb|bank\s+of\s+japan|deficit|trade\s+war)\b",
    re.IGNORECASE,
)
GEO_TAG_RE = re.compile(
    r"\b(?:war|warfare|missile|missiles|sanctions?|military|conflict|invasion|invade[sd]?|airstrikes?|air\s+strikes?|"
    r"strikes?\s+on|nato|nuclear|ceasefire|troops|geopolit\w*|drone\s+attack|attack(?:s|ed)?\s+on|killed|"
    r"iran|israel|russia|ukraine|taiwan|north\s+korea|hormuz|coup|martial\s+law)\b",
    re.IGNORECASE,
)

COIN_SHOCK_PATTERNS = (
    ("hacked",            re.compile(r"\bhacked\b", re.IGNORECASE)),
    ("exploit",           re.compile(r"\bexploit(?:ed)?\b", re.IGNORECASE)),
    ("network halt",      re.compile(r"\bnetwork\s+halt(?:ed|s)?\b", re.IGNORECASE)),
    ("blockchain halted", re.compile(r"\bblockchain\s+halted\b", re.IGNORECASE)),
    ("outage",            re.compile(r"\boutage\b", re.IGNORECASE)),
    ("delisted",          re.compile(r"\bdelisted\b", re.IGNORECASE)),
    ("sec lawsuit",       re.compile(r"\bsec\s+lawsuit\b", re.IGNORECASE)),
    ("depeg",             re.compile(r"\bde-?peg(?:s|ged|ging)?\b", re.IGNORECASE)),
)

_LOCK = threading.Lock()
_MEM_CACHE = None  # dict: {"updated_at": float, "feeds_ok": [...], "feeds_failed": [...], "headlines": [...]}


def _env_bool(name, default=True):
    v = os.environ.get(name)
    if v is None or str(v).strip() == "":
        return default
    return str(v).strip().lower() not in ("0", "false", "no", "off")


def _env_float(name, default):
    v = os.environ.get(name)
    if v is None or str(v).strip() == "":
        return float(default)
    try:
        return float(v)
    except Exception:
        return float(default)


def _cache_path():
    return os.environ.get("TIMELESS_FUNDAMENTALS_CACHE") or DEFAULT_CACHE_PATH


def _parse_iso_utc(s):
    if not s:
        return None
    s = str(s).strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _fmt_cst(ts):
    if ts is None:
        return None
    return datetime.fromtimestamp(float(ts), tz=CST).strftime("%Y-%m-%d %H:%M CST")


def _fmt_countdown(delta_sec):
    sec = int(max(0, round(delta_sec)))
    if sec < 60:
        return "<1m"
    mins = sec // 60
    if mins < 60:
        return "%dm" % mins
    hrs = mins // 60
    rem_m = mins % 60
    if hrs < 24:
        return "%dh %dm" % (hrs, rem_m) if rem_m else "%dh" % hrs
    days = hrs // 24
    rem_h = hrs % 24
    return "%dd %dh" % (days, rem_h) if rem_h else "%dd" % days


def normalize_coin(symbol):
    """Extract base coin ticker from Perps or Polymarket symbol (e.g. 'poly-btc-1h-up' -> 'BTC')."""
    if not symbol:
        return ""
    s = str(symbol).strip().upper()
    if s.startswith("POLY-"):
        parts = s.split("-")
        if len(parts) >= 2:
            return parts[1]
    for sep in ("-", "/", "_"):
        if sep in s:
            s = s.split(sep)[0]
    if s.endswith("USD") and len(s) > 3:
        s = s[:-3]
    if s.endswith("USDT") and len(s) > 4:
        s = s[:-4]
    return s


def check_macro_guard(now_ts=None, pre_min=None, post_min=None, events=None):
    """Check if now_ts is inside an official US macro release blackout window.

    Returns dict: {"active": bool, "enabled": bool, "event": dict|None,
                   "reason": str|None, "next_events": [...]}
    Always fail-open on unexpected errors.
    """
    try:
        now = time.time() if now_ts is None else float(now_ts)
        enabled = _env_bool("FUNDAMENTALS_MACRO_GUARD", True)
        pre = _env_float("MACRO_GUARD_PRE_MIN", 15.0) if pre_min is None else float(pre_min)
        post = _env_float("MACRO_GUARD_POST_MIN", 15.0) if post_min is None else float(post_min)
        evs = MACRO_EVENTS if events is None else events

        active = False
        active_event = None
        reason = None
        upcoming = []

        for ev in evs:
            try:
                dt = _parse_iso_utc(ev.get("utc"))
                if dt is None:
                    continue
                ev_ts = dt.timestamp()
            except Exception:
                continue

            delta_sec = ev_ts - now  # positive = upcoming, negative = already released
            item = {
                "utc": ev.get("utc"),
                "event_type": ev.get("event_type", "MACRO"),
                "title": ev.get("title", "Macro Event"),
                "impact": ev.get("impact", "HIGH"),
                "ts": ev_ts,
                "cst": _fmt_cst(ev_ts),
                "minutes_until": round(delta_sec / 60.0, 1),
                "countdown": _fmt_countdown(delta_sec) if delta_sec >= 0 else ("T+%dm" % max(0, int(round(-delta_sec / 60.0)))),
            }

            if enabled and not active and (-pre * 60.0 <= (now - ev_ts) <= post * 60.0):
                active = True
                active_event = item
                rel_min = int(round((now - ev_ts) / 60.0))
                t_label = ("T%+dm" % rel_min) if rel_min != 0 else "T+0m"
                reason = "Macro blackout: %s (%s, window -%dm/+%dm)" % (
                    item["title"], t_label, int(pre), int(post)
                )

            if delta_sec >= -post * 60.0 and len(upcoming) < 5:
                upcoming.append(item)

        return {
            "active": active,
            "enabled": enabled,
            "event": active_event,
            "reason": reason,
            "next_events": upcoming,
        }
    except Exception:
        return {"active": False, "enabled": True, "event": None, "reason": None, "next_events": []}


def tag_coins(text):
    """Tag a headline with affected tracked coins, or ['MARKET'] if none match."""
    if not text:
        return ["MARKET"]
    found = []
    for coin, pat in COIN_PATTERNS:
        if pat.search(text):
            found.append(coin)
    return found if found else ["MARKET"]


def feed_category(feed):
    """Return (name, url, category) for a feed tuple; legacy 2-tuples default to CRYPTO."""
    name, url = feed[0], feed[1]
    cat = str(feed[2]).upper() if len(feed) >= 3 and feed[2] else SOURCE_CATEGORIES.get(name, "CRYPTO")
    return name, url, (cat if cat in CATEGORIES else "CRYPTO")


def category_for_source(source_name, category=None):
    if category and str(category).upper() in CATEGORIES:
        return str(category).upper()
    return SOURCE_CATEGORIES.get(source_name, "CRYPTO")


def build_tags(title, coins=None, category=None):
    """Display tags: coin tags (or MARKET) + MACRO (macro feeds/keywords) + GEO (geopolitical keywords)."""
    c_list = list(coins) if coins is not None else tag_coins(title)
    tags = list(c_list)
    t = title or ""
    if (category == "MACRO" or MACRO_TAG_RE.search(t)) and "MACRO" not in tags:
        tags.append("MACRO")
    if GEO_TAG_RE.search(t) and "GEO" not in tags:
        tags.append("GEO")
    return tags


def detect_shock(title, coins=None):
    """Return (is_shock: bool, shock_term: str|None, shock_scope: 'MARKET'|'COIN'|None)."""
    if not title:
        return False, None, None
    c_list = coins if coins is not None else tag_coins(title)
    for term, pat in MARKET_SHOCK_PATTERNS:
        if pat.search(title):
            return True, term, "MARKET"
    for term, pat in MACRO_SHOCK_PATTERNS:
        if pat.search(title):
            return True, term, "MARKET"
    for term, pat in GEO_SHOCK_PATTERNS:
        if pat.search(title):
            return True, term, "MARKET"
    has_specific_coin = any(c != "MARKET" for c in c_list)
    if has_specific_coin:
        for term, pat in COIN_SHOCK_PATTERNS:
            if pat.search(title):
                return True, term, "COIN"
    return False, None, None


def _clean_text(s):
    if not s:
        return ""
    s = html.unescape(str(s))
    s = re.sub(r"<[^>]+>", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def _parse_pubdate(s):
    if not s:
        return None
    s = str(s).strip()
    try:
        dt = email.utils.parsedate_to_datetime(s)
        if dt is not None:
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc).timestamp()
    except Exception:
        pass
    try:
        dt = _parse_iso_utc(s)
        if dt is not None:
            return dt.timestamp()
    except Exception:
        pass
    return None


def parse_rss_xml(xml_bytes, source_name, now_ts=None, category=None):
    """Parse RSS 2.0 or Atom XML bytes into normalized headline dicts."""
    now = time.time() if now_ts is None else float(now_ts)
    if not xml_bytes:
        return []
    root = ET.fromstring(xml_bytes)
    items = root.findall(".//item")
    is_atom = False
    if not items:
        items = root.findall(".//{http://www.w3.org/2005/Atom}entry")
        is_atom = True

    out = []
    for it in items:
        if is_atom:
            title_el = it.find("{http://www.w3.org/2005/Atom}title")
            link_el = it.find("{http://www.w3.org/2005/Atom}link")
            date_el = (it.find("{http://www.w3.org/2005/Atom}updated")
                       or it.find("{http://www.w3.org/2005/Atom}published"))
            title = _clean_text(title_el.text if title_el is not None else "")
            link = (link_el.attrib.get("href", "") if link_el is not None else "").strip()
            pub_raw = date_el.text if date_el is not None else ""
        else:
            title = _clean_text(it.findtext("title") or "")
            link = (it.findtext("link") or "").strip()
            pub_raw = (it.findtext("pubDate")
                       or it.findtext("{http://purl.org/dc/elements/1.1/}date")
                       or "")
        if not title:
            continue
        pub_ts = _parse_pubdate(pub_raw)
        if pub_ts is None:
            pub_ts = now
        coins = tag_coins(title)
        is_shock, shock_term, shock_scope = detect_shock(title, coins)
        cat = category_for_source(source_name, category)
        out.append({
            "title": title,
            "source": source_name,
            "link": link,
            "published_ts": round(pub_ts, 1),
            "published_cst": _fmt_cst(pub_ts),
            "category": cat,
            "coins": coins,
            "tags": build_tags(title, coins, cat),
            "is_shock": is_shock,
            "shock_term": shock_term,
            "shock_scope": shock_scope,
        })
    return out


def _fetch_one_feed(source_name, url, timeout=RSS_TIMEOUT_SEC, category=None):
    req = urllib.request.Request(
        url,
        headers={"User-Agent": USER_AGENT, "Accept": "application/rss+xml, application/xml, text/xml, */*"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = resp.read()
    return parse_rss_xml(data, source_name, category=category)


def _read_disk_cache():
    path = _cache_path()
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict) and isinstance(data.get("headlines"), list):
            return data
    except Exception:
        pass
    return None


def _write_disk_cache(data):
    path = _cache_path()
    try:
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        tmp = path + ".tmp%d" % os.getpid()
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(tmp, path)
    except Exception:
        pass


def _get_cached_news():
    global _MEM_CACHE
    with _LOCK:
        mem = _MEM_CACHE
    disk = _read_disk_cache()
    if mem is None:
        if disk is not None:
            with _LOCK:
                _MEM_CACHE = disk
        return disk
    if disk is not None and (disk.get("updated_at") or 0) > (mem.get("updated_at") or 0):
        with _LOCK:
            _MEM_CACHE = disk
        return disk
    return mem


def refresh_news_cache(now_ts=None, force=False, feeds=None):
    """Fetch public crypto, macro, and world RSS feeds (in parallel), deduplicate, and save cache.

    Never raises; returns the updated cache dict (or prior cache if all feeds fail).
    """
    global _MEM_CACHE
    now = time.time() if now_ts is None else float(now_ts)
    cached = _get_cached_news()
    if not force and cached and (now - float(cached.get("updated_at") or 0)) < NEWS_REFRESH_SEC:
        return cached

    feed_list = [feed_category(f) for f in (RSS_FEEDS if feeds is None else feeds)]
    all_items = []
    feeds_ok = []
    feeds_failed = []

    def _one(feed):
        name, url, cat = feed
        try:
            return name, _fetch_one_feed(name, url, category=cat)
        except Exception:
            return name, None

    results = []
    if feed_list:
        try:
            from concurrent.futures import ThreadPoolExecutor
            with ThreadPoolExecutor(max_workers=min(8, len(feed_list))) as ex:
                results = list(ex.map(_one, feed_list))
        except Exception:
            results = [_one(f) for f in feed_list]
    for name, items in results:
        if items:
            all_items.extend(items)
            feeds_ok.append(name)
        else:
            feeds_failed.append(name)

    if not all_items and cached:
        # Keep prior headlines on total outage, just note failure
        updated = dict(cached)
        updated["feeds_ok"] = feeds_ok
        updated["feeds_failed"] = feeds_failed
        return updated

    # Deduplicate by normalized title
    seen = set()
    deduped = []
    all_items.sort(key=lambda x: float(x.get("published_ts") or 0), reverse=True)
    for it in all_items:
        key = re.sub(r"[^a-z0-9]+", "", (it.get("title") or "").lower())[:80]
        if not key or key in seen:
            continue
        seen.add(key)
        deduped.append(it)

    # GB-66: keep the newest items PER CATEGORY so a high-volume category cannot evict
    # crypto/macro/world shocks from the cache, then store newest-first.
    per_cat = {}
    kept = []
    for it in deduped:
        c = it.get("category") or category_for_source(it.get("source"))
        it["category"] = c
        if not it.get("tags"):
            it["tags"] = build_tags(it.get("title"), it.get("coins"), c)
        n = per_cat.get(c, 0)
        if n >= MAX_PER_CATEGORY_CACHE or len(kept) >= MAX_HEADLINES_CACHE:
            continue
        per_cat[c] = n + 1
        kept.append(it)
    deduped = kept

    data = {
        "updated_at": round(now, 1),
        "updated_at_cst": _fmt_cst(now),
        "feeds_ok": feeds_ok,
        "feeds_failed": feeds_failed,
        "headlines": deduped,
    }
    with _LOCK:
        _MEM_CACHE = data
    _write_disk_cache(data)
    return data


def refresh_if_stale(now_ts=None):
    """Convenience helper for background loops (only hits network when TTL expired)."""
    try:
        return refresh_news_cache(now_ts=now_ts, force=False)
    except Exception:
        return None


def _active_shocks(headlines, now_ts, window_min=None):
    win = _env_float("NEWS_SHOCK_WINDOW_MIN", 45.0) if window_min is None else float(window_min)
    out = []
    for h in headlines or []:
        if not h.get("is_shock"):
            continue
        pub_ts = h.get("published_ts")
        if pub_ts is None:
            continue
        age_min = (now_ts - float(pub_ts)) / 60.0
        # Allow small future clock skew (-5m) up to +window_min
        if -5.0 <= age_min <= win:
            item = dict(h)
            item["age_min"] = round(max(0.0, age_min), 1)
            out.append(item)
    return out


def check_news_shock(symbol=None, now_ts=None, headlines=None, window_min=None):
    """Check cached headlines for an active shock affecting symbol (or MARKET).

    Never performs network I/O; fails open on any error or empty cache.
    """
    try:
        if not _env_bool("FUNDAMENTALS_NEWS_GUARD", True):
            return {"active": False, "headline": None, "reason": None}
        now = time.time() if now_ts is None else float(now_ts)
        if headlines is None:
            cached = _get_cached_news()
            headlines = (cached or {}).get("headlines") or []
        shocks = _active_shocks(headlines, now, window_min=window_min)
        if not shocks:
            return {"active": False, "headline": None, "reason": None}
        coin = normalize_coin(symbol)
        for s in shocks:
            scope = s.get("shock_scope")
            coins = s.get("coins") or []
            if scope == "MARKET" or not coin or coin in coins:
                reason = "News shock (%s, %s, %.0fm ago): %s" % (
                    s.get("shock_term") or "shock",
                    s.get("source") or "RSS",
                    s.get("age_min") or 0.0,
                    (s.get("title") or "")[:90],
                )
                return {"active": True, "headline": s, "reason": reason}
        return {"active": False, "headline": None, "reason": None}
    except Exception:
        return {"active": False, "headline": None, "reason": None}


def check_entry_guard(symbol, now_ts=None, headlines=None):
    """Combined entry guard for Perps (BRAIN) and Polymarket (PREDICT).

    Checks Macro Event Calendar Guard first, then Live Crypto News Shock Guard.
    Strictly fails OPEN (blocked=False) on any error.
    """
    try:
        now = time.time() if now_ts is None else float(now_ts)
        mg = check_macro_guard(now_ts=now)
        if mg.get("active"):
            return {
                "blocked": True,
                "kind": "MACRO",
                "reason": mg.get("reason"),
                "event": mg.get("event"),
            }
        ng = check_news_shock(symbol=symbol, now_ts=now, headlines=headlines)
        if ng.get("active"):
            return {
                "blocked": True,
                "kind": "NEWS_SHOCK",
                "reason": ng.get("reason"),
                "event": ng.get("headline"),
            }
        return {"blocked": False, "kind": None, "reason": None, "event": None}
    except Exception:
        return {"blocked": False, "kind": None, "reason": None, "event": None}


def balanced_headlines(headlines, limit=MAX_HEADLINES_SNAPSHOT):
    """Pick up to limit headlines round-robin across CRYPTO/MACRO/WORLD (newest first in
    each category), then return them sorted newest-first. Never raises."""
    try:
        limit = int(limit)
        buckets = {c: [] for c in CATEGORIES}
        for h in headlines or []:
            c = h.get("category") or category_for_source(h.get("source"))
            buckets.setdefault(c if c in CATEGORIES else "CRYPTO", []).append(h)
        for c in buckets:
            buckets[c].sort(key=lambda x: float(x.get("published_ts") or 0), reverse=True)
        picked = []
        idx = 0
        while len(picked) < limit and any(idx < len(b) for b in buckets.values()):
            for c in CATEGORIES:
                b = buckets.get(c) or []
                if idx < len(b) and len(picked) < limit:
                    picked.append(b[idx])
            idx += 1
        picked.sort(key=lambda x: float(x.get("published_ts") or 0), reverse=True)
        return picked
    except Exception:
        return list(headlines or [])[:limit]


def _count_categories(headlines):
    out = {c: 0 for c in CATEGORIES}
    for h in headlines or []:
        c = h.get("category") or category_for_source(h.get("source"))
        out[c] = out.get(c, 0) + 1
    return out


def _feeds_by_category(feeds_ok):
    out = {c: [] for c in CATEGORIES}
    for name in feeds_ok or []:
        out.setdefault(SOURCE_CATEGORIES.get(name, "CRYPTO"), []).append(name)
    return out


def get_fundamentals_snapshot(now_ts=None, refresh=False, allow_network=True):
    """Return full Fundamentals JSON snapshot for /api/intel and /api/state.

    Pass allow_network=False for /api/state so it is strictly cache-only (<1ms).
    """
    now = time.time() if now_ts is None else float(now_ts)
    try:
        mg = check_macro_guard(now_ts=now)
        if refresh:
            cached = refresh_news_cache(now_ts=now, force=True)
        elif allow_network:
            cached = refresh_news_cache(now_ts=now, force=False)
        else:
            cached = _get_cached_news()

        raw_headlines = (cached or {}).get("headlines") or []
        win = _env_float("NEWS_SHOCK_WINDOW_MIN", 45.0)
        news_enabled = _env_bool("FUNDAMENTALS_NEWS_GUARD", True)

        headlines_out = []
        active_shock = None
        shock_count = 0
        # Guard status reflects every cached headline (not just the displayed subset)
        for h in _active_shocks(raw_headlines, now, window_min=win):
            shock_count += 1
            if active_shock is None and news_enabled:
                active_shock = h
        for h in balanced_headlines(raw_headlines, MAX_HEADLINES_SNAPSHOT):
            pub_ts = h.get("published_ts")
            age_min = round(max(0.0, (now - float(pub_ts)) / 60.0), 1) if pub_ts is not None else None
            is_fresh_shock = bool(h.get("is_shock") and age_min is not None and -5.0 <= age_min <= win)
            headlines_out.append({
                "title": h.get("title") or "",
                "source": h.get("source") or "",
                "link": h.get("link") or "",
                "published_ts": pub_ts,
                "published_cst": h.get("published_cst") or _fmt_cst(pub_ts),
                "age_min": age_min,
                "category": h.get("category") or category_for_source(h.get("source")),
                "coins": h.get("coins") or ["MARKET"],
                "tags": h.get("tags") or build_tags(
                    h.get("title"), h.get("coins") or ["MARKET"],
                    h.get("category") or category_for_source(h.get("source"))),
                "is_shock": bool(h.get("is_shock")),
                "shock_active": is_fresh_shock,
                "shock_term": h.get("shock_term"),
                "shock_scope": h.get("shock_scope"),
            })

        if mg.get("active"):
            guard_status = "MACRO_BLACKOUT"
            active_guard = {"kind": "MACRO", "reason": mg.get("reason"), "event": mg.get("event")}
        elif active_shock is not None:
            guard_status = "NEWS_SHOCK"
            active_guard = {
                "kind": "NEWS_SHOCK",
                "reason": "News shock (%s, %s): %s" % (
                    active_shock.get("shock_term") or "shock",
                    active_shock.get("source") or "RSS",
                    (active_shock.get("title") or "")[:90],
                ),
                "event": active_shock,
            }
        else:
            guard_status = "CLEAR"
            active_guard = None

        upd = (cached or {}).get("updated_at")
        return {
            "ok": True,
            "guard_status": guard_status,
            "active_guard": active_guard,
            "macro_guard_enabled": bool(mg.get("enabled", True)),
            "news_guard_enabled": news_enabled,
            "next_macro_events": mg.get("next_events") or [],
            "headlines": headlines_out,
            "shock_count": shock_count,
            "feeds_ok": (cached or {}).get("feeds_ok") or [],
            "feeds_failed": (cached or {}).get("feeds_failed") or [],
            "feeds_total": len(RSS_FEEDS),
            "feeds_by_category": _feeds_by_category((cached or {}).get("feeds_ok") or []),
            "headline_counts": _count_categories(headlines_out),
            "updated_at": upd,
            "updated_at_cst": (cached or {}).get("updated_at_cst") or _fmt_cst(upd),
            "cache_age_sec": round(now - float(upd), 1) if upd is not None else None,
        }
    except Exception as e:
        return {
            "ok": False,
            "error": type(e).__name__,
            "guard_status": "CLEAR",
            "active_guard": None,
            "macro_guard_enabled": True,
            "news_guard_enabled": True,
            "next_macro_events": [],
            "headlines": [],
            "shock_count": 0,
            "feeds_ok": [],
            "feeds_failed": [],
            "feeds_total": len(RSS_FEEDS),
            "feeds_by_category": {},
            "headline_counts": {},
            "updated_at": None,
            "updated_at_cst": None,
            "cache_age_sec": None,
        }


class FundamentalsLoop(threading.Thread):
    """Background daemon thread started by desk.py to keep the RSS cache warm."""
    daemon = True

    def __init__(self, stop_event, log=None, interval=NEWS_REFRESH_SEC):
        super().__init__(name="FUNDAMENTALS")
        self.stop_event = stop_event
        self.log = log or (lambda m: None)
        self.interval = float(interval)

    def run(self):
        last_upd = None
        while not self.stop_event.is_set():
            try:
                res = refresh_news_cache(force=False)
                if res and res.get("updated_at") != last_upd:
                    last_upd = res.get("updated_at")
                    self.log("fundamentals news refreshed: %d headlines (%d/%d feeds ok)" % (
                        len(res.get("headlines") or []),
                        len(res.get("feeds_ok") or []),
                        len(RSS_FEEDS),
                    ))
            except Exception as e:
                self.log("fundamentals refresh err: %s" % type(e).__name__)
            self.stop_event.wait(min(60.0, self.interval))
