"""
Match score predictions for the Table & Fixtures tab.

1. Team strength from players. Every finished GW's `event/{gw}/live/` lists each
   player's expected goals and the fixture(s) he played in, so summing a club's
   players gives its xG in every match, and the opponent's sum its xG conceded.
   A team's attack is the time-decayed average of
       ALPHA × xG  +  (1 − ALPHA) × actual goals
   (defence the same, conceded), shrunk towards the league average with
   PRIOR_WEIGHT pseudo-matches so early-season numbers don't run wild.

2. Expected goals for a fixture (a standard multiplicative Poisson model):
       λ_home = attack_home × defence_away / league_avg × home_adv × k_home
       λ_away = attack_away × defence_home / league_avg / home_adv × k_away
   Win/draw/loss come from independent Poisson score grids. The shown score is
   the most likely scoreline *within* the most likely result, so a 55% home win
   reads "2–1" rather than the ever-present "1–1".

3. Backtest, then calibrate. Every finished GW is first predicted with the
   default model, using only the weeks before it, and compared with the real
   result. Then, over the last CALIB_GWS finished GWs, the xG weight ALPHA is
   picked from ALPHA_GRID by Poisson log-likelihood, and the home/away goal
   scales k are set to actual ÷ predicted goals (shrunk towards 1, since 30
   matches is a small sample). Last, a draw margin is picked from DRAW_GRID:
   when the home and away win chances are within it, the call is a draw.
   Poisson models almost never make a draw the single likeliest result, though
   about a quarter of matches end level.

4. Upcoming fixtures use the calibrated model on all finished matches. For the
   next gameweek only, a team's attack also drops when attackers are ruled out:
   × (1 − AVAIL_WEIGHT × share of the team's season xG+xA from players under
   50% to play). Replacements cover part of the loss, hence the 0.5 weight.
"""

import math
import threading
import time

from .cache import get_bootstrap, get_fixtures, get_event_live

DEFAULT_ALPHA = 0.7
ALPHA_GRID = (0.0, 0.25, 0.5, 0.7, 0.85, 1.0)
DECAY = 0.85            # weight of a match one GW older
PRIOR_WEIGHT = 3.0      # pseudo-matches at league average
DEFAULT_LEAGUE_AVG = 1.35
CALIB_GWS = 3
DRAW_GRID = (0.0, 0.05, 0.1, 0.15)
K_SHRINK = 30.0         # matches; k = 1 + (raw − 1) × n / (n + K_SHRINK)
AVAIL_WEIGHT = 0.5
MAX_GOALS = 8
_TTL = 1800

_lock = threading.Lock()
_cache: dict = {}


def _done(f: dict) -> bool:
    return bool(f.get("finished") or f.get("finished_provisional"))


# ── data assembly (pure) ─────────────────────────────────────

def match_xg(live_by_gw: dict, fixtures: list, player_team: dict) -> dict:
    """{fixture_id: [xg_home, xg_away]} summed from players' expected goals.
    A player with two fixtures in a GW (double GW) has his xG split evenly."""
    by_id = {f["id"]: f for f in fixtures}
    out: dict = {}
    for live in live_by_gw.values():
        for el in live.get("elements", []):
            stats = el.get("stats", {})
            if not stats.get("minutes"):
                continue
            xg = float(stats.get("expected_goals") or 0)
            fx = [e["fixture"] for e in el.get("explain", []) if e.get("fixture") in by_id]
            team = player_team.get(el["id"])
            for fid in fx:
                f = by_id[fid]
                side = 0 if f["team_h"] == team else 1 if f["team_a"] == team else None
                if side is None:
                    continue  # moved clubs since; can't tell which side he played for
                out.setdefault(fid, [0.0, 0.0])[side] += xg / len(fx)
    return out


def build_games(fixtures: list, xg: dict) -> list:
    games = []
    for f in fixtures:
        if not _done(f) or f.get("event") is None or f.get("team_h_score") is None:
            continue
        hxg, axg = xg.get(f["id"], (None, None))
        games.append({
            "id": f["id"], "gw": f["event"], "home": f["team_h"], "away": f["team_a"],
            "hg": f["team_h_score"], "ag": f["team_a_score"],
            # no player data for the match (shouldn't happen) → goals stand in for xG
            "hxg": f["team_h_score"] if hxg is None else hxg,
            "axg": f["team_a_score"] if axg is None else axg,
        })
    return games


# ── model (pure) ─────────────────────────────────────────────

def fit(games: list, before_gw: int, alpha: float = DEFAULT_ALPHA) -> dict:
    """Team attack/defence from matches in GWs before `before_gw`."""
    past = [g for g in games if g["gw"] < before_gw]
    sums: dict = {}
    home_tot = away_tot = wsum = 0.0
    for g in past:
        w = DECAY ** (before_gw - 1 - g["gw"])
        h = alpha * g["hxg"] + (1 - alpha) * g["hg"]
        a = alpha * g["axg"] + (1 - alpha) * g["ag"]
        for team, scored, conceded in ((g["home"], h, a), (g["away"], a, h)):
            s = sums.setdefault(team, [0.0, 0.0, 0.0])
            s[0] += w * scored
            s[1] += w * conceded
            s[2] += w
        home_tot += w * h
        away_tot += w * a
        wsum += w
    avg = (home_tot + away_tot) / (2 * wsum) if wsum else DEFAULT_LEAGUE_AVG
    hfa = math.sqrt(home_tot / away_tot) if wsum and away_tot > 0 else 1.1
    hfa = min(max(hfa, 1.0), 1.3)
    teams = {t: {"att": (s[0] + PRIOR_WEIGHT * avg) / (s[2] + PRIOR_WEIGHT),
                 "def": (s[1] + PRIOR_WEIGHT * avg) / (s[2] + PRIOR_WEIGHT)}
             for t, s in sums.items()}
    return {"teams": teams, "avg": avg, "hfa": hfa}


def expected_goals(model: dict, home: int, away: int, k_home: float = 1.0, k_away: float = 1.0,
                   avail_home: float = 1.0, avail_away: float = 1.0) -> tuple:
    avg = model["avg"]
    neutral = {"att": avg, "def": avg}
    h, a = model["teams"].get(home, neutral), model["teams"].get(away, neutral)
    lam_h = h["att"] * a["def"] / avg * model["hfa"] * k_home * avail_home
    lam_a = a["att"] * h["def"] / avg / model["hfa"] * k_away * avail_away
    return lam_h, lam_a


def _pmf(lam: float) -> list:
    return [math.exp(-lam) * lam ** k / math.factorial(k) for k in range(MAX_GOALS + 1)]


def outcome(lam_h: float, lam_a: float, draw_margin: float = 0.0) -> dict:
    ph, pa = _pmf(lam_h), _pmf(lam_a)
    grid = {(i, j): ph[i] * pa[j] for i in range(MAX_GOALS + 1) for j in range(MAX_GOALS + 1)}
    p = {"H": sum(v for (i, j), v in grid.items() if i > j),
         "D": sum(v for (i, j), v in grid.items() if i == j),
         "A": sum(v for (i, j), v in grid.items() if i < j)}
    result = "D" if abs(p["H"] - p["A"]) < draw_margin else max(p, key=p.get)
    same = {"H": lambda i, j: i > j, "D": lambda i, j: i == j, "A": lambda i, j: i < j}[result]
    # ties (e.g. 1-0 vs 2-0) go to the scoreline nearer the expected goals
    score = max((s for s in grid if same(*s)),
                key=lambda s: (round(grid[s], 4), -abs(s[0] - lam_h) - abs(s[1] - lam_a)))
    return {"home_goals": score[0], "away_goals": score[1], "result": result,
            "xg_home": round(lam_h, 2), "xg_away": round(lam_a, 2),
            "p_home": round(p["H"], 3), "p_draw": round(p["D"], 3), "p_away": round(p["A"], 3)}


def _result(h: int, a: int) -> str:
    return "H" if h > a else "A" if h < a else "D"


def _log_lik(lam: float, k: int) -> float:
    lam = max(lam, 1e-6)
    return k * math.log(lam) - lam - math.lgamma(k + 1)


def backtest(games: list, gws: list, alpha: float = DEFAULT_ALPHA,
             k_home: float = 1.0, k_away: float = 1.0, draw_margin: float = 0.0) -> list:
    """Predict every match in `gws` from the weeks before it only."""
    rows = []
    for gw in gws:
        model = fit(games, gw, alpha)
        for g in (g for g in games if g["gw"] == gw):
            lam_h, lam_a = expected_goals(model, g["home"], g["away"], k_home, k_away)
            o = outcome(lam_h, lam_a, draw_margin)
            rows.append({**o, "id": g["id"], "gw": gw, "home": g["home"], "away": g["away"],
                         "actual_home": g["hg"], "actual_away": g["ag"],
                         "result_hit": o["result"] == _result(g["hg"], g["ag"]),
                         "exact_hit": (o["home_goals"], o["away_goals"]) == (g["hg"], g["ag"]),
                         "log_lik": _log_lik(lam_h, g["hg"]) + _log_lik(lam_a, g["ag"])})
    return rows


def metrics(rows: list) -> dict:
    n = len(rows)
    if not n:
        return {"matches": 0}
    return {
        "matches": n,
        "result_hits": sum(r["result_hit"] for r in rows),
        "exact_hits": sum(r["exact_hit"] for r in rows),
        "goal_error": round(sum(abs(r["xg_home"] - r["actual_home"]) + abs(r["xg_away"] - r["actual_away"])
                                for r in rows) / (2 * n), 2),
        "log_lik": round(sum(r["log_lik"] for r in rows) / n, 3),
    }


def _shrunk(actual: float, predicted: float, n: int) -> float:
    if predicted <= 0:
        return 1.0
    return round(1 + (actual / predicted - 1) * n / (n + K_SHRINK), 3)


def calibrate(games: list, window: list) -> dict:
    """Learn ALPHA and home/away goal scales from the backtest over `window`."""
    if not window:
        return {"window": [], "alpha": DEFAULT_ALPHA, "k_home": 1.0, "k_away": 1.0, "draw_margin": 0.0,
                "before": metrics([]), "after": metrics([])}
    before = backtest(games, window)
    best_alpha = max(ALPHA_GRID, key=lambda al: sum(r["log_lik"] for r in backtest(games, window, al)))
    rows = backtest(games, window, best_alpha)
    n = len(rows)
    k_home = _shrunk(sum(r["actual_home"] for r in rows), sum(r["xg_home"] for r in rows), n)
    k_away = _shrunk(sum(r["actual_away"] for r in rows), sum(r["xg_away"] for r in rows), n)
    # first margin with the most correct results (smallest wins ties)
    draw_margin = max(DRAW_GRID, key=lambda m: (
        sum(r["result_hit"] for r in backtest(games, window, best_alpha, k_home, k_away, m)), -m))
    after = backtest(games, window, best_alpha, k_home, k_away, draw_margin)
    return {"window": window, "alpha": best_alpha, "k_home": k_home, "k_away": k_away,
            "draw_margin": draw_margin,
            "before": metrics(before), "after": metrics(after)}


def availability(bootstrap: dict) -> dict:
    """{team_id: (attack multiplier, [names of missing key attackers])} for the next GW."""
    totals: dict = {}
    missing: dict = {}
    for e in bootstrap.get("elements", []):
        xgi = float(e.get("expected_goals") or 0) + float(e.get("expected_assists") or 0)
        team = e.get("team")
        totals[team] = totals.get(team, 0.0) + xgi
        chance = e.get("chance_of_playing_next_round")
        out = (chance is not None and chance < 50) or e.get("status") in ("i", "s", "u", "n")
        if out and xgi > 0:
            missing.setdefault(team, []).append((xgi, e.get("web_name", "")))
    result = {}
    for team, total in totals.items():
        lost = missing.get(team, [])
        share = sum(x for x, _ in lost) / total if total else 0.0
        names = [n for x, n in sorted(lost, reverse=True) if total and x / total >= 0.05][:3]
        result[team] = (round(1 - AVAIL_WEIGHT * min(share, 1.0), 3), names)
    return result


def predict(bootstrap: dict, fixtures: list, live_by_gw: dict) -> dict:
    player_team = {e["id"]: e["team"] for e in bootstrap.get("elements", [])}
    teams = {t["id"]: t.get("short_name", "") for t in bootstrap.get("teams", [])}
    games = build_games(fixtures, match_xg(live_by_gw, fixtures, player_team))

    by_gw: dict = {}
    for f in fixtures:
        if f.get("event"):
            by_gw.setdefault(f["event"], []).append(_done(f))
    finished = sorted(gw for gw, flags in by_gw.items() if all(flags))
    window = finished[-CALIB_GWS:] if len(finished) > CALIB_GWS else finished[1:]
    cal = calibrate(games, window)

    # Every played match, predicted out-of-sample with the default ("first") model
    played_gws = sorted({g["gw"] for g in games if g["gw"] > 1})
    past = {r["id"]: {k: v for k, v in r.items() if k not in ("home", "away", "log_lik")}
            for r in backtest(games, played_gws)}

    upcoming = [f for f in fixtures if not _done(f) and f.get("event")]
    next_gw = min((f["event"] for f in upcoming), default=None)
    avail = availability(bootstrap)
    model = fit(games, (max(finished) if finished else 0) + 1, cal["alpha"])
    future = {}
    for f in upcoming:
        h, a = f["team_h"], f["team_a"]
        ah, mh = avail.get(h, (1.0, [])) if f["event"] == next_gw else (1.0, [])
        aa, ma = avail.get(a, (1.0, [])) if f["event"] == next_gw else (1.0, [])
        lam_h, lam_a = expected_goals(model, h, a, cal["k_home"], cal["k_away"], ah, aa)
        future[f["id"]] = {**outcome(lam_h, lam_a, cal["draw_margin"]), "missing_home": mh, "missing_away": ma}

    last = finished[-1] if finished else None
    last_rows = backtest(games, [last]) if last and last > 1 else []
    return {
        "backtest": {
            "gameweek": last,
            "metrics": metrics(last_rows),
            "matches": [{"home": teams.get(r["home"], ""), "away": teams.get(r["away"], ""),
                         "pred": f'{r["home_goals"]}-{r["away_goals"]}',
                         "actual": f'{r["actual_home"]}-{r["actual_away"]}',
                         "result_hit": r["result_hit"], "exact_hit": r["exact_hit"]}
                        for r in last_rows],
        },
        "calibration": cal,
        "past": past,
        "upcoming": future,
        "next_gameweek": next_gw,
    }


def get_predictions() -> dict:
    with _lock:
        entry = _cache.get("pred")
        if entry and time.time() - entry["ts"] < _TTL:
            return entry["data"]
    bootstrap, fixtures = get_bootstrap(), get_fixtures()
    gws = sorted({f["event"] for f in fixtures if f.get("event") and _done(f)})
    live = {gw: get_event_live(gw) for gw in gws}
    data = predict(bootstrap, fixtures, live)
    data["past"] = {str(k): v for k, v in data["past"].items()}
    data["upcoming"] = {str(k): v for k, v in data["upcoming"].items()}
    with _lock:
        _cache["pred"] = {"ts": time.time(), "data": data}
    return data
