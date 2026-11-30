"""
Recent-form signal: who has been blanking or not playing lately.

The ML ensemble (ml_predictions.py) learns from season-long per-90 stats, so a
player who has scored 0 for a month — or stopped getting minutes — still looks
as good as his season average. This module looks at the last WINDOW finished
gameweeks (one `event/{gw}/live/` request each, cached forever once the GW is
finished) and returns, per player:

  * factor — multiplier applied to the predicted score. Each GW where the player
    scored 0 or less (including not playing at all) counts as a blank; blanks
    are weighted towards the most recent weeks, and
    blank_factor = 1 − BLANK_PENALTY × weighted blank share, so blanking every
    week → ×0.4 and blanking only the oldest week → ×0.92. It is multiplied by a
    minutes factor, MINUTES_FLOOR + (1 − MINUTES_FLOOR) × min(1, weighted
    average minutes / FULL_MINUTES), so late-sub cameos (1 pt, never a "blank")
    still count against a player. Not playing at all → ×0.4 × 0.4 = ×0.16.
  * active — whether the player is actually getting minutes now: PLAYED_MINUTES+
    in at least 2 of his team's last 3 matches, or 60+ in the most recent one.
    Transfers, Squad Builder and Smart Picks never suggest inactive players.

Gameweeks in which the player's team had no fixture (blank GWs) are skipped, so
a postponed match doesn't count against anyone. Before ≥ MIN_GWS gameweeks are
finished there isn't enough history: the result is empty and callers treat every
player as factor 1, active.
"""

import threading
import time

import requests

from .cache import get_bootstrap, get_fixtures

API = "https://fantasy.premierleague.com/api"
WINDOW = 4
MIN_GWS = 2
RECENCY_WEIGHTS = (1.0, 0.75, 0.5, 0.35)  # most recent GW first
BLANK_PENALTY = 0.6
MINUTES_FLOOR = 0.4
FULL_MINUTES = 60
PLAYED_MINUTES = 30  # fewer is a cameo, not a real appearance
ACTIVE_LOOKBACK = 3
ACTIVE_MIN_PLAYED = 2
ACTIVE_RECENT_MINUTES = 60
_TTL = 1800

_lock = threading.Lock()
_live_cache: dict = {}   # gw -> {pid: (minutes, points)}, finished GWs only
_result_cache: dict = {}

NEUTRAL = {"factor": 1.0, "active": True, "points": [], "minutes": [], "blanks": 0}


def finished_gameweeks(bootstrap: dict, fixtures: list) -> list:
    """GW ids whose fixtures are all played, oldest first (FPL's `finished`
    flag lags behind bonus processing, so fixtures decide)."""
    by_gw: dict = {}
    for f in fixtures:
        if f.get("event"):
            by_gw.setdefault(f["event"], []).append(
                bool(f.get("finished") or f.get("finished_provisional")))
    done = {gw for gw, flags in by_gw.items() if flags and all(flags)}
    done |= {e["id"] for e in bootstrap.get("events", []) if e.get("finished")}
    return sorted(done)


def teams_played(fixtures: list, gws: list) -> dict:
    out = {gw: set() for gw in gws}
    for f in fixtures:
        if f.get("event") in out:
            out[f["event"]].update((f["team_h"], f["team_a"]))
    return out


def compute_form(live_by_gw: dict, played: dict, player_team: dict) -> dict:
    """
    Pure scoring. live_by_gw: {gw: {pid: (minutes, points)}} for the window;
    played: {gw: set(team ids with a fixture)}; player_team: {pid: team id}.
    Returns {pid: {"factor", "active", "points", "minutes", "blanks"}} with
    points/minutes oldest first.
    """
    gws = sorted(live_by_gw, reverse=True)  # most recent first
    result = {}
    for pid, team in player_team.items():
        rows = [live_by_gw[gw].get(pid, (0, 0)) for gw in gws if team in played.get(gw, ())]
        if not rows:
            result[pid] = dict(NEUTRAL)
            continue
        weights = RECENCY_WEIGHTS[:len(rows)]
        blank_share = sum(w for w, (_m, pts) in zip(weights, rows) if pts <= 0) / sum(weights)
        avg_minutes = sum(w * min(m, 90) for w, (m, _p) in zip(weights, rows)) / sum(weights)
        minutes_factor = MINUTES_FLOOR + (1 - MINUTES_FLOOR) * min(1.0, avg_minutes / FULL_MINUTES)
        recent = rows[:ACTIVE_LOOKBACK]
        played_recent = sum(1 for m, _p in recent if m >= PLAYED_MINUTES)
        active = (played_recent >= min(ACTIVE_MIN_PLAYED, len(recent))
                  or rows[0][0] >= ACTIVE_RECENT_MINUTES)
        result[pid] = {
            "factor": round((1 - BLANK_PENALTY * blank_share) * minutes_factor, 3),
            "active": active,
            "points": [p for _m, p in reversed(rows)],
            "minutes": [m for m, _p in reversed(rows)],
            "blanks": sum(1 for _m, p in rows if p <= 0),
        }
    return result


def _live(gw: int) -> dict:
    with _lock:
        if gw in _live_cache:
            return _live_cache[gw]
    r = requests.get(f"{API}/event/{gw}/live/", timeout=20)
    r.raise_for_status()
    data = {el["id"]: (int(el["stats"].get("minutes") or 0), int(el["stats"].get("total_points") or 0))
            for el in r.json().get("elements", [])}
    with _lock:
        _live_cache[gw] = data
    return data


def get_recent_form() -> dict:
    """{player_id: form dict} for every player; {} when there's too little
    history or the FPL API is unreachable (callers then fall back to neutral)."""
    with _lock:
        entry = _result_cache.get("form")
        if entry and time.time() - entry["ts"] < _TTL:
            return entry["data"]
    try:
        bootstrap = get_bootstrap()
        fixtures = get_fixtures()
        gws = finished_gameweeks(bootstrap, fixtures)[-WINDOW:]
        if len(gws) < MIN_GWS:
            result = {}
        else:
            live = {gw: _live(gw) for gw in gws}
            result = compute_form(live, teams_played(fixtures, gws),
                                  {e["id"]: e["team"] for e in bootstrap.get("elements", [])})
    except Exception:
        return {}  # don't cache a failure; try again next request
    with _lock:
        _result_cache["form"] = {"ts": time.time(), "data": result}
    return result


def form_of(form: dict, pid: int) -> dict:
    return form.get(pid) or NEUTRAL


def apply_form(scores: dict, form: dict) -> dict:
    """Scale {player_id: score} by each player's recent-form factor."""
    return {pid: round(score * form_of(form, pid)["factor"], 2) for pid, score in scores.items()}
