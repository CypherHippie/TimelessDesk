"""Macro event blackout calendar (FOMC, CPI, NFP).

Pure stdlib. Reads macro_events.json and pauses new entries within +/- window_min
minutes of scheduled high-impact US macro releases. Open positions keep their stops active.
"""
import json
import os
from datetime import datetime, timezone

BASE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_EVENTS_PATH = os.path.join(BASE, "macro_events.json")
DEFAULT_WINDOW_MIN = 15

_cache = {"path": None, "mtime": None, "events": []}


def _parse_utc(s):
    if not s:
        return None
    try:
        s = str(s).strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except Exception:
        return None


def load_events(path=None):
    p = path or DEFAULT_EVENTS_PATH
    try:
        mt = os.path.getmtime(p)
    except OSError:
        return []
    if _cache["path"] == p and _cache["mtime"] == mt:
        return _cache["events"]
    try:
        with open(p, "r", encoding="utf-8") as f:
            data = json.load(f)
        raw = data.get("events", []) if isinstance(data, dict) else data
        parsed = []
        for ev in raw:
            dt = _parse_utc(ev.get("utc"))
            if dt is not None:
                parsed.append({
                    "name": str(ev.get("name") or ev.get("category") or "Macro Event"),
                    "category": str(ev.get("category") or "MACRO"),
                    "utc": ev.get("utc"),
                    "dt": dt,
                })
        parsed.sort(key=lambda x: x["dt"])
        _cache.update(path=p, mtime=mt, events=parsed)
        return parsed
    except Exception:
        return []


def in_macro_blackout(now_utc=None, window_min=DEFAULT_WINDOW_MIN, events=None):
    """Return (blocked: bool, event_name: str | None) if now_utc is within +/- window_min."""
    now = now_utc or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    else:
        now = now.astimezone(timezone.utc)
    evs = events if events is not None else load_events()
    win_sec = float(window_min) * 60.0
    for ev in evs:
        dt = ev["dt"] if isinstance(ev.get("dt"), datetime) else _parse_utc(ev.get("utc"))
        if dt is None:
            continue
        if abs((now - dt).total_seconds()) <= win_sec:
            return True, ev.get("name") or ev.get("category") or "Macro Event"
    return False, None


def next_macro_event(now_utc=None, events=None):
    """Return the next upcoming macro event dict (without datetime object), or None."""
    now = now_utc or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    else:
        now = now.astimezone(timezone.utc)
    evs = events if events is not None else load_events()
    for ev in evs:
        dt = ev["dt"] if isinstance(ev.get("dt"), datetime) else _parse_utc(ev.get("utc"))
        if dt is None:
            continue
        if dt >= now:
            mins = int((dt - now).total_seconds() // 60)
            return {
                "name": ev.get("name"),
                "category": ev.get("category"),
                "utc": ev.get("utc"),
                "minutes_until": mins,
            }
    return None
