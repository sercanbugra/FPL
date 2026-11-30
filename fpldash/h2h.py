"""
Head-to-head league report for the Mini League tab (/api/h2h?id=).

FPL pairs managers each gameweek in an H2H league; a win is 3 points, a draw 1.
Data: `leagues-h2h/{id}/standings/` and every page of
`leagues-h2h-matches/league/{id}/` (the full season's fixture list, with
results filled in as GWs are played). A match counts as played once FPL has
marked a result on it (win/draw/loss flags), so future fixtures are left out.

build_h2h() is pure and returns:
  table    — standings plus points against, last-5 form and current streak
  stats    — the headline cards:
             luck        actual H2H wins vs "all-play" wins (your score against
                         every rival that week), the fairest measure of whether
                         the fixture list helped or hurt
             biggest_win largest winning margin
             robbed      highest score that still lost
             streak      longest winning run (ties go to the most recent)
  latest   — the most recent played GW's results
  next     — the given manager's next fixture with form and past meetings
"""

from .mini_league import API, _get_json

MAX_MATCH_PAGES = 20  # 50 matches a page; a 20-team league is 380 matches


def _played(m: dict) -> bool:
    return bool(m.get("entry_1_win") or m.get("entry_1_draw") or m.get("entry_1_loss")) \
        and not m.get("is_bye") and m.get("entry_2_entry")


def _side(m: dict, n: int) -> tuple:
    return m[f"entry_{n}_entry"], m[f"entry_{n}_points"]


def build_h2h(league: dict, standings: list, matches: list, my_entry: int | None = None) -> dict:
    managers = {s["entry"]: {
        "entry": s["entry"], "team": s.get("entry_name", ""), "player": s.get("player_name", ""),
        "rank": s.get("rank"), "last_rank": s.get("last_rank"),
        "won": s.get("matches_won", 0), "drawn": s.get("matches_drawn", 0),
        "lost": s.get("matches_lost", 0), "points": s.get("total", 0),
        "points_for": s.get("points_for", 0), "points_against": 0, "form": [],
    } for s in standings}

    played = sorted((m for m in matches if _played(m)), key=lambda m: (m["event"], m["id"]))
    # one row per manager per match: (gw, me, my pts, opponent, their pts)
    games = []
    for m in played:
        (a, ap), (b, bp) = _side(m, 1), _side(m, 2)
        games += [(m["event"], a, ap, b, bp), (m["event"], b, bp, a, ap)]

    by_manager: dict = {}
    for g in games:
        by_manager.setdefault(g[1], []).append(g)
    for eid, rows in by_manager.items():
        if eid not in managers:
            continue
        managers[eid]["points_against"] = sum(r[4] for r in rows)
        managers[eid]["form"] = ["W" if r[2] > r[4] else "D" if r[2] == r[4] else "L" for r in rows][-5:]

    def streaks(rows):
        best, best_end, cur = 0, None, 0
        for r in rows:
            cur = cur + 1 if r[2] > r[4] else 0
            if cur > best:
                best, best_end = cur, r[0]
        # current run of identical results, newest first
        res = ["W" if r[2] > r[4] else "D" if r[2] == r[4] else "L" for r in rows]
        run = 0
        for x in reversed(res):
            if res and x == res[-1]:
                run += 1
            else:
                break
        return best, best_end, (res[-1] if res else None, run)

    # All-play: each week, your score against every other manager's that week
    scores_by_gw: dict = {}
    for gw, me, pts, *_ in games:
        scores_by_gw.setdefault(gw, {})[me] = pts
    allplay = {eid: 0.0 for eid in managers}
    for week in scores_by_gw.values():
        if len(week) < 2:
            continue
        for eid, pts in week.items():
            if eid not in allplay:
                continue
            beaten = sum(1 for o, op in week.items() if o != eid and pts > op)
            level = sum(1 for o, op in week.items() if o != eid and pts == op)
            allplay[eid] += (beaten + 0.5 * level) / (len(week) - 1)

    table = sorted(managers.values(), key=lambda r: (r["rank"] or 999))
    for r in table:
        best, best_end, current = streaks(by_manager.get(r["entry"], []))
        r["best_streak"], r["best_streak_end"] = best, best_end
        r["streak"] = {"result": current[0], "length": current[1]}
        r["expected_wins"] = round(allplay.get(r["entry"], 0.0), 1)
        r["luck"] = round(r["won"] + 0.5 * r["drawn"] - allplay.get(r["entry"], 0.0), 1)
    allplay_order = sorted(table, key=lambda r: -r["expected_wins"])
    for i, r in enumerate(allplay_order, start=1):
        r["allplay_rank"] = i

    def name(eid):
        return managers.get(eid, {}).get("team", "?")

    last_gw = played[-1]["event"] if played else None
    stats = []
    if games:
        lucky = max(table, key=lambda r: r["luck"])
        unlucky = min(table, key=lambda r: r["luck"])
        stats.append({"key": "lucky", "emoji": "🍀", "title": "Luckiest draw", "entry": lucky["entry"],
                      "value": lucky["luck"], "unit": "wins",
                      "detail": f'{lucky["won"]} wins from a schedule worth {lucky["expected_wins"]}. '
                                f'#{lucky["rank"]} in the table, #{lucky["allplay_rank"]} on all-play'})
        stats.append({"key": "unlucky", "emoji": "⛈️", "title": "Cursed fixtures", "entry": unlucky["entry"],
                      "value": unlucky["luck"], "unit": "wins",
                      "detail": f'{unlucky["won"]} wins, but their scores deserved {unlucky["expected_wins"]}. '
                                f'#{unlucky["rank"]} in the table, #{unlucky["allplay_rank"]} on all-play'})
        win_rows = [g for g in games if g[2] > g[4]]
        if win_rows:
            big = max(win_rows, key=lambda g: (g[2] - g[4], g[2]))
            stats.append({"key": "thrash", "emoji": "💥", "title": "Biggest thrashing", "entry": big[1],
                          "value": big[2] - big[4], "unit": "pts",
                          "detail": f"{big[2]}–{big[4]} against {name(big[3])} in GW{big[0]}"})
        loss_rows = [g for g in games if g[2] < g[4]]
        if loss_rows:
            robbed = max(loss_rows, key=lambda g: (g[2], g[0]))
            stats.append({"key": "robbed", "emoji": "🚨", "title": "Daylight robbery", "entry": robbed[1],
                          "value": robbed[2], "unit": "pts",
                          "detail": f"Scored {robbed[2]} and still lost to {name(robbed[3])} ({robbed[4]}) in GW{robbed[0]}"})
        # ties go to the most recent run, so a streak still going wins
        streaker = max(table, key=lambda r: (r["best_streak"], r["best_streak_end"] or 0))
        if streaker["best_streak"]:
            n = streaker["best_streak"]
            alive = streaker["best_streak_end"] == last_gw and streaker["streak"]["result"] == "W"
            tied = sum(1 for r in table if r["best_streak"] == n) - 1
            detail = (f"{n} wins in a row and still going" if alive
                      else f"{n} wins in a row, ending GW{streaker['best_streak_end']}")
            if tied:
                detail += f" ({tied} other{'s' if tied > 1 else ''} also managed {n})"
            stats.append({"key": "streak", "emoji": "🔥", "title": "Longest win streak", "entry": streaker["entry"],
                          "value": n, "unit": "wins", "detail": detail})

    latest = [{"home": _side(m, 1)[0], "home_points": m["entry_1_points"],
               "away": _side(m, 2)[0], "away_points": m["entry_2_points"]}
              for m in played if m["event"] == last_gw]

    nxt = None
    if my_entry in managers:
        upcoming = sorted((m for m in matches if not _played(m) and not m.get("is_bye")
                           and my_entry in (m.get("entry_1_entry"), m.get("entry_2_entry"))),
                          key=lambda m: m["event"])
        if upcoming:
            m = upcoming[0]
            opp = m["entry_2_entry"] if m["entry_1_entry"] == my_entry else m["entry_1_entry"]

            def recent_avg(eid):
                rows = by_manager.get(eid, [])[-5:]
                return round(sum(r[2] for r in rows) / len(rows), 1) if rows else None
            meetings = [{"gw": g[0], "mine": g[2], "theirs": g[4]}
                        for g in by_manager.get(my_entry, []) if g[3] == opp]
            nxt = {"gameweek": m["event"], "opponent": opp,
                   "my_avg5": recent_avg(my_entry), "their_avg5": recent_avg(opp),
                   "meetings": meetings}

    return {"league": {"id": league.get("id"), "name": league.get("name", "")},
            "table": table, "stats": stats, "latest_gw": last_gw, "latest": latest,
            "next": nxt, "my_entry": my_entry}


def get_h2h(league_id: int, my_entry: int | None = None) -> dict:
    standings, page = [], 1
    while True:
        data = _get_json(f"{API}/leagues-h2h/{league_id}/standings/?page_standings={page}")
        standings += data["standings"]["results"]
        if not data["standings"].get("has_next") or page >= 10:
            break
        page += 1
    league = data.get("league", {})

    matches, page = [], 1
    while page <= MAX_MATCH_PAGES:
        data = _get_json(f"{API}/leagues-h2h-matches/league/{league_id}/?page={page}")
        matches += data.get("results", [])
        if not data.get("has_next"):
            break
        page += 1
    return build_h2h(league, standings, matches, my_entry)
