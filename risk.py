"""Grok Desk hard risk limits.

These are constants. Only the owner may change them, by editing this file.
Nothing in the running desk writes to this module. verify_risk_integrity()
checks every value against the owner's original numbers and that this file
has not changed since the desk started; any failure raises, and the desk
treats any exception from this module as a kill-switch trigger.
"""
import hashlib
import os

MAX_EQUITY_PER_TRADE = 0.35          # 35% of equity per trade
CAREFUL_MAX_EQUITY_PER_TRADE = 0.15  # 15% in CAREFUL market mode
MAX_OPEN_POSITIONS = 3
STOP_LOSS_PCT = -0.05               # -5% (leveraged perps: stop sits on price)
NO_BUYS_STOP_LOSS_PCT = -0.03       # -3% in NO_BUYS mode
TAKE_PROFIT_TIERS = (0.25, 0.60, 1.20)  # +25% / +60% / +120%
MAX_SLIPPAGE_PCT = 0.02             # 2%
DAILY_LOSS_KILL_PCT = -0.15         # -15% daily loss = kill switch
CONSECUTIVE_LOSSES_PAUSE = 3
LOSS_PAUSE_MINUTES = 30
LIMIT_ORDER_CANCEL_SECONDS = 3
ALARM_BLIND_EXIT_SECONDS = 5
MEME_GATE_THRESHOLD = 0.72
ECHO_MAX_WEIGHT = 0.15
PAPER_STARTING_EQUITY_USD = 1000.0   # simulated PAPER equity, never a real balance
KILL_SWITCH_DEADLINE_SECONDS = 3

_EXPECTED = {
    "MAX_EQUITY_PER_TRADE": 0.35,
    "CAREFUL_MAX_EQUITY_PER_TRADE": 0.15,
    "MAX_OPEN_POSITIONS": 3,
    "STOP_LOSS_PCT": -0.05,
    "NO_BUYS_STOP_LOSS_PCT": -0.03,
    "TAKE_PROFIT_TIERS": (0.25, 0.60, 1.20),
    "MAX_SLIPPAGE_PCT": 0.02,
    "DAILY_LOSS_KILL_PCT": -0.15,
    "CONSECUTIVE_LOSSES_PAUSE": 3,
    "LOSS_PAUSE_MINUTES": 30,
    "LIMIT_ORDER_CANCEL_SECONDS": 3,
    "ALARM_BLIND_EXIT_SECONDS": 5,
    "MEME_GATE_THRESHOLD": 0.72,
    "ECHO_MAX_WEIGHT": 0.15,
    "PAPER_STARTING_EQUITY_USD": 1000.0,
    "KILL_SWITCH_DEADLINE_SECONDS": 3,
}

_FILE = os.path.abspath(__file__)


def _file_hash():
    with open(_FILE, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


_STARTUP_HASH = _file_hash()


def verify_risk_integrity():
    """Raise RuntimeError if any hard limit differs from the owner's values
    or if risk.py changed on disk since start. Returns True otherwise."""
    g = globals()
    for name, want in _EXPECTED.items():
        got = g.get(name, None)
        if got != want or type(got) != type(want):
            raise RuntimeError("risk integrity failure: %s changed" % name)
    if _file_hash() != _STARTUP_HASH:
        raise RuntimeError("risk integrity failure: risk.py modified on disk")
    if not (TAKE_PROFIT_TIERS[0] < TAKE_PROFIT_TIERS[1] < TAKE_PROFIT_TIERS[2]):
        raise RuntimeError("risk integrity failure: tier order")
    return True


def max_fraction_for_mode(market_mode):
    if market_mode == "CAREFUL":
        return CAREFUL_MAX_EQUITY_PER_TRADE
    return MAX_EQUITY_PER_TRADE


def stop_pct_for_mode(market_mode):
    if market_mode == "NO_BUYS":
        return NO_BUYS_STOP_LOSS_PCT
    return STOP_LOSS_PCT
