import time
import threading
from unittest.mock import patch, MagicMock

from django.test import TestCase, Client, override_settings


class SmokeTests(TestCase):
    def setUp(self):
        self.client = Client()

    @override_settings(SECURE_SSL_REDIRECT=False)
    def test_index_page_renders(self):
        resp = self.client.get("/")
        self.assertEqual(resp.status_code, 200)
        self.assertIn(b"FPL Dashboard", resp.content)

    @override_settings(SECURE_SSL_REDIRECT=False)
    def test_index_page_has_polygon_tab(self):
        resp = self.client.get("/")
        self.assertIn(b"drawPolygonBtn", resp.content)
        self.assertIn(b"radarChart", resp.content)

    @override_settings(SECURE_SSL_REDIRECT=False)
    def test_index_page_has_smart_picks(self):
        resp = self.client.get("/")
        self.assertIn(b"Smart Picks", resp.content)
        self.assertIn(b"smart-picks-list", resp.content)


class CacheTests(TestCase):
    """Unit-test the in-process TTL cache without hitting the network."""

    def setUp(self):
        # Reset cache store between tests
        from fpldash import cache as c
        with c._lock:
            c._store.clear()

    def _make_mock_response(self, payload):
        mock = MagicMock()
        mock.json.return_value = payload
        mock.raise_for_status.return_value = None
        return mock

    def test_cache_returns_same_object_on_second_call(self):
        from fpldash import cache as c
        payload = {"elements": [], "teams": [], "events": []}
        with patch("fpldash.cache.requests.get", return_value=self._make_mock_response(payload)) as mock_get:
            first = c.get_bootstrap()
            second = c.get_bootstrap()
        # Network should only be called once
        self.assertEqual(mock_get.call_count, 1)
        self.assertIs(first, second)

    def test_cache_refetches_after_ttl(self):
        from fpldash import cache as c
        payload = {"elements": [], "teams": [], "events": []}
        with patch("fpldash.cache.requests.get", return_value=self._make_mock_response(payload)) as mock_get:
            c.get_bootstrap()
            # Artificially expire the cache entry
            with c._lock:
                c._store["bootstrap"]["ts"] = time.time() - c._TTL - 1
            c.get_bootstrap()
        self.assertEqual(mock_get.call_count, 2)

    def test_compute_team_fdr_empty_fixtures(self):
        from fpldash.cache import compute_team_fdr
        bootstrap = {"events": [{"id": 30, "is_current": True}], "teams": []}
        with patch("fpldash.cache.get_fixtures", return_value=[]):
            result = compute_team_fdr(bootstrap)
        self.assertEqual(result, {})

    def test_compute_team_fdr_calculates_averages(self):
        from fpldash.cache import compute_team_fdr
        # Current GW = 30, so we want fixtures for GW 31-33
        bootstrap = {"events": [{"id": 30, "is_current": True}], "teams": []}
        fixtures = [
            {"event": 31, "team_h": 1, "team_a": 2, "team_h_difficulty": 2, "team_a_difficulty": 4},
            {"event": 32, "team_h": 3, "team_a": 1, "team_h_difficulty": 3, "team_a_difficulty": 5},
        ]
        with patch("fpldash.cache.get_fixtures", return_value=fixtures):
            result = compute_team_fdr(bootstrap)
        # Team 1: home GW31 FDR=2, away GW32 FDR=5 → avg 3.5
        self.assertAlmostEqual(result[1], 3.5)
        # Team 2: away GW31 FDR=4
        self.assertAlmostEqual(result[2], 4.0)
        # Team 3: home GW32 FDR=3
        self.assertAlmostEqual(result[3], 3.0)


def _synthetic_bootstrap():
    """
    6 teams, 1 GK + 2 DEF + 2 MID + 1 FWD per team (36 players total) —
    enough spread to satisfy the 2-5-5-3 squad quotas and the 3-per-club
    cap with room to spare. ep_next varies by player so the ILP has a
    real optimisation to do; ep_next/ep_this are set (not points_per_game)
    so this doubles as a test of the cold-start (preseason) fallback path.
    """
    elements = []
    pid = 1

    def add(pos, team, price, ep):
        nonlocal pid
        elements.append({
            "id": pid,
            "first_name": "Test",
            "second_name": f"Player{pid}",
            "web_name": f"P{pid}",
            "team": team,
            "element_type": pos,
            "now_cost": int(round(price * 10)),
            "selected_by_percent": str(5 + (pid % 40)),
            "chance_of_playing_next_round": None,
            "ep_next": str(ep),
            "ep_this": str(ep),
            "points_per_game": "0.0",
            "photo": f"{pid}.jpg",
        })
        pid += 1

    teams = list(range(1, 7))
    for t in teams:
        add(1, t, 4.0 + (t % 3) * 0.5, 3.0 + (t % 3))       # 1 GK per team
    for t in teams:
        for k in range(2):
            add(2, t, 4.0 + k * 1.5, 2.5 + k * 1.5)         # 2 DEF per team
    for t in teams:
        for k in range(2):
            add(3, t, 4.5 + k * 2.0, 3.0 + k * 2.0)         # 2 MID per team
    for t in teams:
        add(4, t, 4.5 + (t % 3) * 2.5, 2.0 + (t % 3) * 2.5)  # 1 FWD per team

    return {
        "elements": elements,
        "teams": [{"id": t, "name": f"Team{t}"} for t in teams],
        "events": [{"id": 1, "is_current": True}],
    }


class SquadBuilderTests(TestCase):
    """Unit-test the squad-building ILP without hitting the network or the ML models."""

    def setUp(self):
        from fpldash import squad_builder as sb
        with sb._lock:
            sb._cache.clear()

    def _build(self, budget=100.0, form=None):
        from fpldash import squad_builder as sb
        bootstrap = _synthetic_bootstrap()
        with patch("fpldash.squad_builder.get_bootstrap", return_value=bootstrap), \
             patch("fpldash.squad_builder.compute_team_fdr", return_value={t: 3.0 for t in range(1, 7)}), \
             patch("fpldash.squad_builder.get_ml_predicted_scores", return_value={}), \
             patch("fpldash.squad_builder.get_recent_form", return_value=form or {}):
            return sb.build_squads(budget=budget)

    def test_squads_are_budget_and_position_legal(self):
        result = self._build(budget=100.0)
        self.assertGreater(len(result["squads"]), 0)

        for squad in result["squads"]:
            starters = [p for grp in squad["starters"].values() for p in grp]
            all_players = starters + squad["bench"]
            self.assertEqual(len(all_players), 15)
            self.assertEqual(len(starters), 11)
            self.assertEqual(len(squad["bench"]), 4)
            self.assertLessEqual(squad["total_cost"], 100.0)
            self.assertAlmostEqual(squad["budget_left"], round(100.0 - squad["total_cost"], 1))

            pos_counts = {"GK": 0, "DEF": 0, "MID": 0, "FWD": 0}
            team_counts = {}
            for p in all_players:
                pos_counts[p["position"]] += 1
                team_counts[p["team_id"]] = team_counts.get(p["team_id"], 0) + 1
                # Cold-start fallback: predicted score must come from ep_next, never 0
                self.assertGreater(p["predicted"], 0)

            self.assertEqual(pos_counts, {"GK": 2, "DEF": 5, "MID": 5, "FWD": 3})
            self.assertTrue(all(c <= 3 for c in team_counts.values()))

            starter_ids = {p["id"] for p in starters}
            self.assertIn(squad["captain"]["id"], starter_ids)
            self.assertIn(squad["vice_captain"]["id"], starter_ids)
            self.assertNotEqual(squad["captain"]["id"], squad["vice_captain"]["id"])

    def test_build_squads_result_is_cached(self):
        from fpldash import squad_builder as sb
        bootstrap = _synthetic_bootstrap()
        with patch("fpldash.squad_builder.get_bootstrap", return_value=bootstrap) as mock_bs, \
             patch("fpldash.squad_builder.compute_team_fdr", return_value={t: 3.0 for t in range(1, 7)}), \
             patch("fpldash.squad_builder.get_ml_predicted_scores", return_value={}), \
             patch("fpldash.squad_builder.get_recent_form", return_value={}):
            sb.build_squads(budget=100.0)
            sb.build_squads(budget=100.0)
        self.assertEqual(mock_bs.call_count, 1)

    def test_inactive_players_are_left_out(self):
        bootstrap = _synthetic_bootstrap()
        benched = {e["id"]: {"factor": 0.4, "active": False, "points": [0, 0, 0, 0],
                             "minutes": [0, 0, 0, 0], "blanks": 4}
                   for e in bootstrap["elements"] if e["id"] % 4 == 0}
        result = self._build(form=benched)
        self.assertGreater(len(result["squads"]), 0)
        for squad in result["squads"]:
            ids = {p["id"] for grp in squad["starters"].values() for p in grp}
            ids |= {p["id"] for p in squad["bench"]}
            self.assertFalse(ids & set(benched))


class SquadBuilderViewTests(TestCase):
    def setUp(self):
        self.client = Client()

    @override_settings(SECURE_SSL_REDIRECT=False)
    def test_api_squad_builder_clamps_budget_and_returns_json(self):
        canned = {"budget": 110.0, "squads": []}
        with patch("fpldash.views.build_squads", return_value=canned) as mock_build:
            resp = self.client.get("/api/squad-builder", {"budget": "9999"})
        self.assertEqual(resp.status_code, 200)
        mock_build.assert_called_once_with(budget=110.0)
        self.assertEqual(resp.json(), canned)

    @override_settings(SECURE_SSL_REDIRECT=False)
    def test_api_squad_builder_defaults_budget_on_bad_input(self):
        canned = {"budget": 100.0, "squads": []}
        with patch("fpldash.views.build_squads", return_value=canned) as mock_build:
            resp = self.client.get("/api/squad-builder", {"budget": "not-a-number"})
        self.assertEqual(resp.status_code, 200)
        mock_build.assert_called_once_with(budget=100.0)


def _league_bootstrap():
    return {
        "teams": [
            {"id": 1, "name": "Arsenal", "short_name": "ARS", "code": 3},
            {"id": 2, "name": "Chelsea", "short_name": "CHE", "code": 8},
            {"id": 3, "name": "Liverpool", "short_name": "LIV", "code": 14},
        ],
        "events": [
            {"id": 1, "name": "Gameweek 1", "is_current": False, "finished": True},
            {"id": 2, "name": "Gameweek 2", "is_current": True, "deadline_time": "2026-08-22T10:00:00Z"},
            {"id": 3, "name": "Gameweek 3", "is_next": True},
        ],
    }


def _league_fixtures():
    return [
        # GW1: ARS 2-0 CHE, LIV 1-1 ARS
        {"id": 1, "event": 1, "team_h": 1, "team_a": 2, "team_h_score": 2, "team_a_score": 0,
         "finished": True, "started": True, "kickoff_time": "2026-08-15T14:00:00Z"},
        {"id": 2, "event": 1, "team_h": 3, "team_a": 1, "team_h_score": 1, "team_a_score": 1,
         "finished": True, "started": True, "kickoff_time": "2026-08-16T14:00:00Z"},
        # GW2: CHE 3-0 LIV live (not counted), LIV v CHE upcoming
        {"id": 3, "event": 2, "team_h": 2, "team_a": 3, "team_h_score": 3, "team_a_score": 0,
         "finished": False, "started": True, "minutes": 60, "kickoff_time": "2026-08-23T16:30:00Z"},
        {"id": 4, "event": 2, "team_h": 3, "team_a": 2, "team_h_score": None, "team_a_score": None,
         "finished": False, "started": False, "kickoff_time": "2026-08-23T11:30:00Z"},
    ]


class LeagueTests(TestCase):
    def test_table_counts_only_finished_matches_and_sorts(self):
        from fpldash.league import compute_league_table
        table = compute_league_table(_league_bootstrap(), _league_fixtures())
        self.assertEqual([r["short_name"] for r in table], ["ARS", "LIV", "CHE"])
        ars = table[0]
        self.assertEqual((ars["played"], ars["won"], ars["drawn"], ars["lost"]), (2, 1, 1, 0))
        self.assertEqual((ars["gf"], ars["ga"], ars["gd"], ars["points"]), (3, 1, 2, 4))
        self.assertEqual(ars["form"], ["W", "D"])
        self.assertEqual(table[2]["points"], 0)
        self.assertEqual([r["position"] for r in table], [1, 2, 3])

    def test_fixtures_default_to_current_gw_in_kickoff_order(self):
        from fpldash.league import get_gameweek_fixtures
        data = get_gameweek_fixtures(_league_bootstrap(), _league_fixtures())
        self.assertEqual(data["gameweek"], 2)
        self.assertEqual([m["id"] for m in data["fixtures"]], [4, 3])
        self.assertEqual([m["status"] for m in data["fixtures"]], ["upcoming", "live"])
        self.assertEqual(data["fixtures"][1]["home"]["short_name"], "CHE")

    def test_fixtures_default_moves_to_next_gw_once_current_matches_are_played(self):
        from fpldash.league import default_gameweek
        fixtures = _league_fixtures()
        for f in fixtures:
            if f["event"] == 2:
                f["finished_provisional"] = True
        self.assertEqual(default_gameweek(_league_bootstrap(), fixtures), 3)

    def test_fixtures_gw_is_clamped(self):
        from fpldash.league import get_gameweek_fixtures
        data = get_gameweek_fixtures(_league_bootstrap(), _league_fixtures(), gw=99)
        self.assertEqual(data["gameweek"], 3)
        self.assertEqual(data["fixtures"], [])


class LeagueViewTests(TestCase):
    def setUp(self):
        self.client = Client()

    @override_settings(SECURE_SSL_REDIRECT=False)
    def test_api_table_and_fixtures(self):
        with patch("fpldash.views.get_bootstrap", return_value=_league_bootstrap()), \
             patch("fpldash.views.get_fixtures", return_value=_league_fixtures()):
            table = self.client.get("/api/table").json()
            fixtures = self.client.get("/api/fixtures", {"gw": "1"}).json()
            bad_gw = self.client.get("/api/fixtures", {"gw": "abc"}).json()
        self.assertEqual(table[0]["name"], "Arsenal")
        self.assertEqual(fixtures["gameweek"], 1)
        self.assertEqual(len(fixtures["fixtures"]), 2)
        self.assertEqual(bad_gw["gameweek"], 2)

    @override_settings(SECURE_SSL_REDIRECT=False)
    def test_index_page_has_table_and_fixtures_tabs(self):
        resp = self.client.get("/")
        self.assertIn(b'data-tab="table"', resp.content)
        self.assertIn(b'id="fixtures-wrap"', resp.content)


def _mini_league_fixture():
    managers = [
        {"entry": 1, "team": "Alpha", "player": "A", "rank": 1, "last_rank": 2, "total": 0, "event_total": 0},
        {"entry": 2, "team": "Bravo", "player": "B", "rank": 2, "last_rank": 1, "total": 0, "event_total": 0},
        {"entry": 3, "team": "Late", "player": "C", "rank": 3, "last_rank": 3, "total": 0, "event_total": 0},
    ]

    def gw(event, points, total, hit=0, bench=0):
        return {"event": event, "points": points, "total_points": total, "overall_rank": 1000,
                "value": 1000, "bank": 5, "event_transfers": 1 if hit else 0,
                "event_transfers_cost": hit, "points_on_bench": bench}

    histories = {
        1: {"current": [gw(1, 40, 40), gw(2, 90, 126, hit=4, bench=12)], "chips": [{"name": "3xc", "event": 2}]},
        2: {"current": [gw(1, 60, 60), gw(2, 50, 110)], "chips": []},
        3: {"current": [gw(2, 30, 30)], "chips": []},  # joined in GW2
    }
    captains = {(1, 2): {"name": "Haaland", "points": 36}, (2, 2): {"name": "Salah", "points": 8}}
    return managers, histories, captains, [1, 2]


class MiniLeagueTests(TestCase):
    def test_weeks_net_points_and_league_rank(self):
        from fpldash.mini_league import build_weeks
        managers, histories, captains, gws = _mini_league_fixture()
        weeks = build_weeks(managers, histories, captains, gws)
        self.assertEqual(weeks[1][1]["points"], 86)  # 90 minus the -4 hit
        self.assertEqual([weeks[e][0]["league_rank"] for e in (1, 2, 3)], [2, 1, 3])
        self.assertEqual([weeks[e][1]["league_rank"] for e in (1, 2, 3)], [1, 2, 3])
        self.assertIsNone(weeks[3][0]["points"])  # not yet joined
        self.assertEqual(weeks[1][1]["chip"], "3xc")

    def test_weekly_awards(self):
        from fpldash.mini_league import build_weeks, build_awards
        managers, histories, captains, gws = _mini_league_fixture()
        weeks = build_weeks(managers, histories, captains, gws)
        awards = {a["key"]: a for a in build_awards(managers, weeks, gws, 2)}
        self.assertEqual(awards["motw"]["entry"], 1)
        self.assertEqual(awards["spoon"]["entry"], 3)
        self.assertEqual((awards["climber"]["entry"], awards["climber"]["value"]), (1, 1))
        self.assertEqual(awards["faller"]["entry"], 2)
        self.assertEqual(awards["captain"]["value"], 36)
        self.assertEqual(awards["bench"]["value"], 12)
        self.assertEqual(awards["hit"]["value"], -4)
        self.assertIn("chip", awards)
        self.assertEqual(build_awards(managers, weeks, gws, 99), [])

    def test_season_records(self):
        from fpldash.mini_league import build_weeks, build_records
        managers, histories, captains, gws = _mini_league_fixture()
        weeks = build_weeks(managers, histories, captains, gws)
        records = {r["key"]: r for r in build_records(managers, weeks, gws)}
        self.assertEqual((records["high"]["entry"], records["high"]["value"]), (1, 86))
        self.assertEqual(records["wins"]["value"], 1)
        self.assertEqual(records["capsum"]["entry"], 1)
        self.assertEqual(records["hitsum"]["value"], -4)

    @override_settings(SECURE_SSL_REDIRECT=False)
    def test_api_mini_league_rejects_bad_id(self):
        resp = Client().get("/api/mini-league", {"id": "abc"})
        self.assertEqual(resp.status_code, 400)


class MiniLeagueChipsTests(TestCase):
    def test_chip_grid_statuses(self):
        from fpldash.mini_league import build_weeks, build_chips
        managers, histories, captains, gws = _mini_league_fixture()
        weeks = build_weeks(managers, histories, captains, gws)
        chip_defs = [
            {"name": "3xc", "start_event": 1, "stop_event": 19},
            {"name": "wildcard", "start_event": 20, "stop_event": 38},
            {"name": "wildcard", "start_event": 2, "stop_event": 19},
        ]
        grid = build_chips(managers, histories, weeks, gws, chip_defs, current_gw=2)
        # Ordered wildcard (both halves, by start) then triple captain
        self.assertEqual([(s["name"], s["start"]) for s in grid["slots"]],
                         [("wildcard", 2), ("wildcard", 20), ("3xc", 1)])
        alpha = grid["rows"][0]
        self.assertEqual([c["status"] for c in alpha["cells"]], ["available", "upcoming", "used"])
        self.assertEqual((alpha["cells"][2]["gw"], alpha["cells"][2]["points"]), (2, 86))
        self.assertEqual(alpha["used"], 1)

        later = build_chips(managers, histories, weeks, gws, chip_defs, current_gw=25)
        self.assertEqual(later["rows"][1]["cells"][0]["status"], "expired")


class MiniLeagueInsightsTests(TestCase):
    def test_insights(self):
        from fpldash.mini_league import build_weeks, build_insights
        managers, histories, captains, gws = _mini_league_fixture()
        weeks = build_weeks(managers, histories, captains, gws)
        ins = build_insights(managers, weeks, gws)

        self.assertEqual(ins["form"][0]["entry"], 1)
        self.assertEqual(ins["form"][0]["last"], 126)
        self.assertEqual(ins["form"][0]["series"], [40, 86])

        share = {r["entry"]: r for r in ins["captain_share"]}
        self.assertEqual(share[1]["captain_points"], 36)
        self.assertEqual(share[1]["pct"], round(100 * 36 / 126, 1))

        ranges = {r["entry"]: r for r in ins["ranges"]}
        self.assertEqual((ranges[1]["min"], ranges[1]["max"], ranges[1]["avg"]), (40, 86, 63.0))


class GlobalCaptaincyTests(TestCase):
    def test_sample_pages_span_all_ranks(self):
        from fpldash.mini_league import sample_pages
        pages = sample_pages(1_000_000, n=5)
        self.assertEqual(pages[0], 1)
        self.assertEqual(pages[-1], 20_000)  # last page of 1M ranks at 50 per page
        self.assertEqual(len(pages), 5)
        self.assertEqual(sample_pages(30), [1])

    def test_summarize_captains(self):
        from fpldash.mini_league import summarize_captains
        players = {10: {"name": "Haaland", "team": "MCI"}, 20: {"name": "Salah", "team": "LIV"}}

        def picks(cap, chip=None):
            return {"active_chip": chip, "picks": [{"element": 99, "is_captain": False},
                                                   {"element": cap, "is_captain": True}]}

        rows, total, triple = summarize_captains(
            [picks(10), picks(10, "3xc"), picks(20), None, {"picks": []}], players)
        self.assertEqual(total, 3)  # inactive/missing teams are not counted
        self.assertEqual(triple, 1)
        self.assertEqual([(r["name"], r["count"], r["pct"]) for r in rows],
                         [("Haaland", 2, 66.7), ("Salah", 1, 33.3)])

    @override_settings(SECURE_SSL_REDIRECT=False)
    def test_api_captaincy_passes_through(self):
        canned = {"status": "pending", "gameweek": 8, "sample_target": 400}
        with patch("fpldash.views.get_global_captaincy", return_value=canned):
            resp = Client().get("/api/captaincy")
        self.assertEqual(resp.json(), canned)


def _transfer_fixture():
    """
    15-man squad (ids 1-15) plus a small transfer pool (ids 101+).
    `preds` maps id -> ML predicted score; FDR is neutral (3.0) everywhere,
    so xpts = pred * 3 for fully available players.
    """
    def el(pid, pos, team, cost, minutes=900, chance=None, status="a"):
        return {"id": pid, "web_name": f"P{pid}", "element_type": pos, "team": team,
                "now_cost": cost, "minutes": minutes, "status": status,
                "chance_of_playing_next_round": chance, "form": "5.0", "photo": f"{pid}.jpg"}

    squad = [
        el(1, 1, 1, 50), el(2, 1, 2, 40),                                        # GK (2 = bench)
        el(3, 2, 1, 50), el(4, 2, 2, 50), el(5, 2, 3, 50), el(6, 2, 4, 50), el(7, 2, 5, 40),
        el(8, 3, 1, 80), el(9, 3, 2, 70), el(10, 3, 3, 60), el(11, 3, 4, 60), el(12, 3, 5, 50),
        el(13, 4, 3, 100), el(14, 4, 4, 70), el(15, 4, 5, 60),
    ]
    pool = [
        el(101, 3, 1, 65),               # strong MID, but team 1 already has 3 players (1, 3, 8)
        el(102, 3, 6, 64),               # strong MID, affordable for #11 (6.0 + bank 0.5)
        el(103, 3, 6, 90),               # strongest MID but too expensive
        el(104, 1, 6, 45),               # much better GK, but only replaces the bench GK
        el(105, 3, 7, 62, minutes=30),   # great per-90 numbers on barely any minutes
        el(106, 3, 8, 60, chance=25),    # injured
    ]
    preds = {1: 5, 2: 2, 3: 5, 4: 5, 5: 5, 6: 5, 7: 4, 8: 7, 9: 6, 10: 5, 11: 3, 12: 4,
             13: 8, 14: 5, 15: 4, 101: 9, 102: 8, 103: 10, 104: 7, 105: 12, 106: 12}
    bootstrap = {
        "teams": [{"id": t, "short_name": f"T{t}"} for t in range(1, 9)],
        "elements": squad + pool,
        "events": [{"id": gw, "finished": True} for gw in range(1, 11)],
    }
    picks = {"entry_history": {"bank": 5},
             "picks": [{"element": pid, "position": pos}
                       for pos, pid in enumerate([1, 3, 4, 5, 6, 8, 9, 10, 11, 13, 14, 2, 7, 12, 15], start=1)]}
    return bootstrap, picks, preds


class TransferTests(TestCase):
    def test_squad_value_counts_best_xi_captain_and_light_bench(self):
        from fpldash.transfers import squad_value
        bootstrap, picks, preds = _transfer_fixture()
        players = [{"id": e["id"], "element_type": e["element_type"], "xpts": preds[e["id"]]}
                   for e in bootstrap["elements"] if e["id"] <= 15]
        # XI: GK 5; DEF 5,5,5,5 (+ one of them over the 4.0); MID 7,6,5,4? -> best legal XI by xpts
        value = squad_value(players)
        xi_sum = 5 + (5 + 5 + 5 + 5) + (7 + 6 + 5) + (8 + 5 + 4)
        self.assertAlmostEqual(value, xi_sum + 8 + 0.1 * (2 + 4 + 4 + 3))

    def test_suggestions_respect_budget_club_limit_and_minutes(self):
        from fpldash.transfers import suggest_transfers
        bootstrap, picks, preds = _transfer_fixture()
        result = suggest_transfers(bootstrap, picks, preds, {}, n=5)
        swaps = [(s["out"]["id"], s["in"]["id"]) for s in result["suggestions"]]

        self.assertEqual(swaps[0], (11, 102))  # weakest starter -> best affordable, legal MID
        bought = [i for _, i in swaps]
        # P101 is team 1, which already has 3 players: only legal when a team-1 player leaves
        self.assertIn((8, 101), swaps)
        # All suggestions applied together never exceed 3 players per club
        clubs = {e["id"]: e["team"] for e in bootstrap["elements"]}
        final = ({p["element"] for p in picks["picks"]} - {o for o, _ in swaps}) | set(bought)
        counts = {}
        for pid in final:
            counts[clubs[pid]] = counts.get(clubs[pid], 0) + 1
        self.assertLessEqual(max(counts.values()), 3)
        self.assertNotIn(103, bought)          # over budget
        self.assertNotIn(105, bought)          # not enough minutes
        self.assertNotIn(106, bought)          # injured
        self.assertEqual(len(bought), len(set(bought)))
        self.assertEqual(result["suggestions"][0]["bank_after"], 0.1)
        self.assertEqual(result["suggestions"][0]["strength"], "strong")

    def test_bench_upgrade_is_not_worth_much(self):
        from fpldash.transfers import suggest_transfers
        bootstrap, picks, preds = _transfer_fixture()
        result = suggest_transfers(bootstrap, picks, preds, {}, n=5)
        gk = [s for s in result["suggestions"] if s["out"]["id"] == 2]
        # P104 (xpts 21) vs bench GK P2 (xpts 6): a 15-pt raw gain, but he'd only
        # start over P1 (15) -> real gain is the XI difference plus a bench sliver.
        if gk:
            self.assertLess(gk[0]["gain"], 7)

    @override_settings(SECURE_SSL_REDIRECT=False)
    def test_api_transfers_validates_id(self):
        self.assertEqual(Client().get("/api/transfers", {"id": "abc"}).status_code, 400)
        canned = {"bank": 0.0, "horizon": 3, "squad": [], "suggestions": []}
        with patch("fpldash.views.get_transfer_suggestions", return_value=canned) as mock_get:
            resp = Client().get("/api/transfers", {"id": "123"})
        mock_get.assert_called_once_with("123")
        self.assertEqual(resp.json(), canned)


class RecentFormTests(TestCase):
    def _form(self, rows, team_played=None):
        """rows: [(minutes, points)] oldest first, for player 1 of team 1, GWs 1..n."""
        from fpldash.recent_form import compute_form
        live = {gw: {1: r} for gw, r in enumerate(rows, start=1)}
        played = {gw: ({1} if team_played is None or gw in team_played else set()) for gw in live}
        return compute_form(live, played, {1: 1})[1]

    def test_regular_scorer_is_untouched(self):
        f = self._form([(90, 6), (90, 2), (90, 8), (85, 3)])
        self.assertEqual(f["factor"], 1.0)
        self.assertTrue(f["active"])
        self.assertEqual(f["points"], [6, 2, 8, 3])

    def test_blanks_lower_the_factor_most_when_recent(self):
        from fpldash.recent_form import BLANK_PENALTY
        all_blank = self._form([(90, 0), (90, 0), (90, -1), (90, 0)])
        self.assertAlmostEqual(all_blank["factor"], round(1 - BLANK_PENALTY, 3))
        recent_blank = self._form([(90, 5), (90, 5), (90, 5), (90, 0)])
        old_blank = self._form([(90, 0), (90, 5), (90, 5), (90, 5)])
        self.assertLess(recent_blank["factor"], old_blank["factor"])
        self.assertLess(old_blank["factor"], 1.0)
        self.assertEqual(recent_blank["blanks"], 1)

    def test_not_playing_makes_a_player_inactive(self):
        dropped = self._form([(90, 6), (90, 5), (0, 0), (0, 0)])
        self.assertFalse(dropped["active"])
        self.assertLess(dropped["factor"], 0.7)
        rested_once = self._form([(90, 6), (90, 5), (0, 0), (90, 2)])
        self.assertTrue(rested_once["active"])
        back = self._form([(0, 0), (0, 0), (0, 0), (90, 2)])
        self.assertTrue(back["active"])  # 60+ minutes in the latest match
        absent = self._form([(0, 0)] * 4)
        self.assertAlmostEqual(absent["factor"], 0.16)

    def test_late_sub_cameos_count_against_a_player(self):
        cameo = self._form([(2, 1), (7, 1), (63, 13), (19, 1)])
        self.assertFalse(cameo["active"])   # only one real appearance in the last 3
        self.assertLess(cameo["factor"], 0.8)

    def test_team_blank_gameweeks_are_skipped(self):
        f = self._form([(90, 6), (0, 0), (90, 5)], team_played={1, 3})
        self.assertEqual(f["points"], [6, 5])
        self.assertEqual(f["factor"], 1.0)
        self.assertTrue(f["active"])

    def test_finished_gameweeks_use_fixtures(self):
        from fpldash.recent_form import finished_gameweeks
        bootstrap = {"events": [{"id": 1, "finished": True}, {"id": 2, "finished": False},
                                {"id": 3, "finished": False}]}
        fixtures = [{"event": 2, "finished": False, "finished_provisional": True},
                    {"event": 3, "finished": True}, {"event": 3, "finished": False}]
        self.assertEqual(finished_gameweeks(bootstrap, fixtures), [1, 2])

    def test_apply_form_scales_scores(self):
        from fpldash.recent_form import apply_form
        form = {1: {"factor": 0.5, "active": True}}
        self.assertEqual(apply_form({1: 4.0, 2: 3.0}, form), {1: 2.0, 2: 3.0})

    def test_transfers_never_buy_inactive_players(self):
        from fpldash.transfers import suggest_transfers
        bootstrap, picks, preds = _transfer_fixture()
        form = {102: {"factor": 1.0, "active": False, "points": [], "minutes": [], "blanks": 0}}
        result = suggest_transfers(bootstrap, picks, preds, {}, n=5, form=form)
        bought = [s["in"]["id"] for s in result["suggestions"]]
        alts = [a["id"] for s in result["suggestions"] for a in s["alternatives"]]
        self.assertNotIn(102, bought + alts)
        self.assertTrue(bought)


class ScorePredictorTests(TestCase):
    @staticmethod
    def _games(n_gws=6, home_bonus=0):
        """Team 1 dominates (3 xG/goals a match), teams 2-4 are average (1)."""
        from itertools import permutations
        games, fid = [], 0
        pairs = list(permutations([1, 2, 3, 4], 2))
        for gw in range(1, n_gws + 1):
            for h, a in pairs[(gw - 1) * 2 % len(pairs):][:2] or pairs[:2]:
                fid += 1
                hg = (3 if h == 1 else 1) + home_bonus
                ag = 3 if a == 1 else 1
                games.append({"id": fid, "gw": gw, "home": h, "away": a,
                              "hg": hg, "ag": ag, "hxg": hg, "axg": ag})
        return games

    def test_match_xg_sums_players_per_side_and_splits_double_gws(self):
        from fpldash.score_predictor import match_xg
        fixtures = [{"id": 1, "team_h": 1, "team_a": 2}, {"id": 2, "team_h": 3, "team_a": 1}]

        def el(pid, xg, fx, minutes=90):
            return {"id": pid, "stats": {"minutes": minutes, "expected_goals": str(xg)},
                    "explain": [{"fixture": f} for f in fx]}
        live = {5: {"elements": [el(10, 0.8, [1]), el(11, 0.4, [1]), el(20, 0.5, [1]),
                                 el(12, 1.0, [1, 2]),          # double GW: half each
                                 el(13, 2.0, [1], minutes=0),  # didn't play
                                 el(99, 0.7, [1])]}}           # now at a club not in the fixture
        xg = match_xg(live, fixtures, {10: 1, 11: 1, 12: 1, 13: 1, 20: 2, 99: 4})
        self.assertAlmostEqual(xg[1][0], 0.8 + 0.4 + 0.5)
        self.assertAlmostEqual(xg[1][1], 0.5)
        self.assertAlmostEqual(xg[2][1], 0.5)

    def test_fit_uses_only_earlier_weeks_and_ranks_strong_team_first(self):
        from fpldash.score_predictor import fit
        games = self._games()
        model = fit(games, before_gw=4)
        self.assertGreater(model["teams"][1]["att"], model["teams"][2]["att"])
        future = [dict(g, hg=9, hxg=9) for g in games if g["gw"] >= 4]
        self.assertEqual(fit([g for g in games if g["gw"] < 4] + future, 4), model)

    def test_outcome_is_consistent(self):
        from fpldash.score_predictor import outcome
        o = outcome(2.4, 0.6)
        self.assertAlmostEqual(o["p_home"] + o["p_draw"] + o["p_away"], 1.0, places=2)
        self.assertEqual(o["result"], "H")
        self.assertGreater(o["home_goals"], o["away_goals"])
        level = outcome(1.3, 1.2, draw_margin=0.1)
        self.assertEqual(level["result"], "D")
        self.assertEqual(level["home_goals"], level["away_goals"])

    def test_calibration_learns_extra_home_goals(self):
        from fpldash.score_predictor import calibrate
        cal = calibrate(self._games(n_gws=8, home_bonus=1), [6, 7, 8])
        self.assertGreater(cal["k_home"], 1.0)
        self.assertEqual(cal["before"]["matches"], cal["after"]["matches"])
        self.assertIn(cal["alpha"], (0.0, 0.25, 0.5, 0.7, 0.85, 1.0))

    def test_availability_discounts_missing_attackers(self):
        from fpldash.score_predictor import availability, AVAIL_WEIGHT
        boot = {"elements": [
            {"team": 1, "web_name": "Star", "expected_goals": "6", "expected_assists": "2",
             "chance_of_playing_next_round": 0, "status": "i"},
            {"team": 1, "web_name": "Other", "expected_goals": "4", "expected_assists": "0",
             "chance_of_playing_next_round": None, "status": "a"},
            {"team": 2, "web_name": "Fit", "expected_goals": "3", "expected_assists": "1",
             "chance_of_playing_next_round": None, "status": "a"},
        ]}
        av = availability(boot)
        self.assertAlmostEqual(av[1][0], round(1 - AVAIL_WEIGHT * 8 / 12, 3))
        self.assertEqual(av[1][1], ["Star"])
        self.assertEqual(av[2], (1.0, []))

    @override_settings(SECURE_SSL_REDIRECT=False)
    def test_api_predictions(self):
        canned = {"backtest": {}, "calibration": {}, "past": {}, "upcoming": {}}
        with patch("fpldash.views.get_predictions", return_value=canned):
            resp = Client().get("/api/predictions")
        self.assertEqual(resp.json(), canned)


class H2HTests(TestCase):
    @staticmethod
    def _league():
        """4 managers, 3 played GWs + 1 upcoming. A (1) scores big but draws tough pairings."""
        def match(mid, gw, a, ap, b, bp, played=True):
            res = (lambda x, y: (int(x > y), int(x == y), int(x < y))) if played else (lambda x, y: (0, 0, 0))
            w1, d1, l1 = res(ap, bp)
            w2, d2, l2 = res(bp, ap)
            return {"id": mid, "event": gw, "is_bye": False,
                    "entry_1_entry": a, "entry_1_points": ap, "entry_1_win": w1, "entry_1_draw": d1, "entry_1_loss": l1,
                    "entry_2_entry": b, "entry_2_points": bp, "entry_2_win": w2, "entry_2_draw": d2, "entry_2_loss": l2}
        matches = [
            match(1, 1, 1, 80, 2, 90), match(2, 1, 3, 40, 4, 30),
            match(3, 2, 1, 70, 3, 75), match(4, 2, 2, 50, 4, 20),
            match(5, 3, 1, 60, 4, 65), match(6, 3, 2, 55, 3, 45),
            match(7, 4, 1, 0, 2, 0, played=False), match(8, 4, 3, 0, 4, 0, played=False),
        ]
        rec = {1: (0, 0, 3), 2: (3, 0, 0), 3: (2, 0, 1), 4: (1, 0, 2)}
        pf = {1: 210, 2: 195, 3: 160, 4: 115}
        order = [2, 3, 4, 1]
        standings = [{"entry": e, "entry_name": f"T{e}", "player_name": f"P{e}", "rank": order.index(e) + 1,
                      "matches_won": rec[e][0], "matches_drawn": rec[e][1], "matches_lost": rec[e][2],
                      "total": rec[e][0] * 3 + rec[e][1], "points_for": pf[e]} for e in order]
        return {"id": 9, "name": "Test H2H"}, standings, matches

    def test_table_form_and_points_against(self):
        from fpldash.h2h import build_h2h
        d = build_h2h(*self._league(), my_entry=1)
        t = {r["entry"]: r for r in d["table"]}
        self.assertEqual(t[1]["form"], ["L", "L", "L"])
        self.assertEqual(t[1]["points_against"], 90 + 75 + 65)
        self.assertEqual(t[2]["best_streak"], 3)
        self.assertEqual(t[2]["streak"], {"result": "W", "length": 3})

    def test_allplay_luck_finds_the_unlucky_high_scorer(self):
        from fpldash.h2h import build_h2h
        d = build_h2h(*self._league(), my_entry=1)
        t = {r["entry"]: r for r in d["table"]}
        # T1 outscored 2 of 3 rivals every week (but lost to the third) -> 2 all-play wins, 0 real
        self.assertAlmostEqual(t[1]["expected_wins"], round(2 / 3 + 2 / 3 + 2 / 3, 1))
        self.assertLess(t[1]["luck"], -1.5)
        stats = {s["key"]: s for s in d["stats"]}
        self.assertEqual(stats["unlucky"]["entry"], 1)
        self.assertEqual(stats["robbed"]["entry"], 1)
        self.assertEqual(stats["robbed"]["value"], 80)
        self.assertEqual(stats["thrash"]["value"], 30)  # 50-20
        self.assertEqual(stats["streak"]["entry"], 2)
        self.assertIn("still going", stats["streak"]["detail"])

    def test_next_match_and_latest_results(self):
        from fpldash.h2h import build_h2h
        d = build_h2h(*self._league(), my_entry=1)
        self.assertEqual(d["latest_gw"], 3)
        self.assertEqual(len(d["latest"]), 2)
        self.assertEqual(d["next"]["gameweek"], 4)
        self.assertEqual(d["next"]["opponent"], 2)
        self.assertEqual(d["next"]["meetings"], [{"gw": 1, "mine": 80, "theirs": 90}])
        self.assertIsNone(build_h2h(*self._league(), my_entry=999)["next"])

    @override_settings(SECURE_SSL_REDIRECT=False)
    def test_api_h2h(self):
        self.assertEqual(Client().get("/api/h2h", {"id": "x"}).status_code, 400)
        canned = {"league": {}, "table": [], "stats": []}
        with patch("fpldash.views.get_h2h", return_value=canned) as mock_get:
            resp = Client().get("/api/h2h", {"id": "5", "entry": "7"})
        mock_get.assert_called_once_with(5, 7)
        self.assertEqual(resp.json(), canned)
