# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

A Django web app ("FPL Dashboard") for Fantasy Premier League analytics.

## Commands

```bash
pip install -r requirements.txt

python manage.py runserver          # dev server at http://127.0.0.1:8000
python manage.py test -v 2          # full test suite (Django test runner, unittest-based)
python manage.py test fpldash.tests.CacheTests               # one test class
python manage.py test fpldash.tests.CacheTests.test_cache_refetches_after_ttl  # one test
python manage.py check --deploy --fail-level WARNING          # deploy/security checks (run in CI)
python manage.py collectstatic --noinput                      # bundles static assets (whitenoise)
```

CI (`.github/workflows/ci.yml`, Python 3.11) runs `manage.py check --deploy` and
`manage.py test` with `DEBUG=False` on pushes to `main`, `feature/**`, `fix/**` and on
PRs to `main`. Keep both green. Locally, `check --deploy` fails with W009 unless
`SECRET_KEY` is a long random value, so a short dummy key is only good for `test`.
On this Windows checkout the venv is `.venv/`, so tests run as
`DEBUG=False SECRET_KEY=x .venv/Scripts/python.exe manage.py test` (Git Bash).

Config comes from env vars, loaded from `.env` via `python-dotenv`:
`SECRET_KEY`, `DEBUG`, `ALLOWED_HOSTS` (comma-separated), `FPL_TEAM_ID`
(the default manager ID shown in My Squad), `FPL_LEAGUE_ID` (the classic league
shown in the Mini League tab, default `659612`), `FPL_H2H_LEAGUE_ID` (the H2H league
in the Mini League tab's head-to-head section, default `659627`), and `TWITTER_BEARER_TOKEN` (optional;
when set, price-change tweets come from the official X API instead of the scraping
fallbacks).

The app deploys to Fly.io (`fly.toml`, app `fpl-tonwvq`) via the `Dockerfile`
(gunicorn, `PORT=8080`, collectstatic runs at image build). The `app` name in `fly.toml`
must match an app that actually exists under the account (`flyctl apps list`).
A stale or renamed name still passes `flyctl deploy` validation but deploys nowhere
useful. Re-running `fly launch` regenerates `fly.toml` from scratch with a new app name
and resets `PORT` to `8000` while `internal_port` stays `8080`. That causes the classic
"not listening on 0.0.0.0:8080" 502. Deploy with `flyctl deploy --app <name>` and verify
with `flyctl status --app <name>` / `flyctl logs --app <name>` rather than assuming
`fly.toml` is already correct.

## Architecture

This is a single-app Django project: `fplsite` (settings/urls/wsgi) wraps one app, `fpldash`.
There is no database-backed domain model. `db.sqlite3` only holds Django's
built-in tables (admin/auth/sessions). All FPL data is fetched live from the
official FPL API and never persisted. Instead, each module keeps its own in-process,
lock-guarded cache (30-min TTL by default; `cache.get_event_live()` and `mini_league.py`
keep finished-GW data permanently). Every gunicorn worker has its own copy, and Fly.io stops idle machines,
so cold starts refetch everything.

**Data flow**, request → response:

1. `fpldash/cache.py` is the shared cache for
   `https://fantasy.premierleague.com/api/bootstrap-static/` and `.../fixtures/`.
   `get_bootstrap()` and `get_fixtures()` are the only places that hit those two
   endpoints, and everything else reads through them. `compute_team_fdr()` derives
   per-team average fixture difficulty for the next N gameweeks.
2. `fpldash/fpl_data.py` and `fpldash/forecast.py` build pandas DataFrames from bootstrap
   data in the shapes the frontend tables expect. `get_fpl_data()` builds the main stats
   table. `get_forecast_data()` covers the *entire* player pool (~600+) by default
   (`limit=None`). It fetches per-player `element-summary` histories in parallel via
   `ThreadPoolExecutor` and caches them in its own store.
3. `fpldash/ml_predictions.py` trains a 4-model ensemble (Ridge, RandomForest,
   GradientBoosting, XGBoost) on all current-season players' per-90 underlying stats
   (xG, xA, influence, creativity, threat, etc.) against `points_per_game`. It retrains
   each time its cache expires and returns `{player_id: predicted_score}`, already
   scaled by recent form (step 4). This form-adjusted score is the single source of truth
   for "Predicted Score". `forecast.py`, `/api/suggestions`, `squad_builder.py` and
   `transfers.py` all consume it, so don't add a parallel heuristic.
4. `fpldash/recent_form.py` reads `event/{gw}/live/` for the last 4 finished GWs through
   `cache.get_event_live()`. That cache is permanent once a GW's fixtures are all
   finished. The module returns per-player `factor` and `active` values:
   - `factor`: weeks on ≤0 points and low recent minutes cut the score by up to ×0.16,
     weighted toward the latest GW. Team blank GWs are skipped.
   - `active`: 30+ minutes in 2 of the team's last 3 matches, or 60+ in the latest.
     Transfers, Squad Builder and Smart Picks never suggest inactive players.

   `get_recent_form()` returns `{}` on any error or before 2 GWs are finished, and
   callers then treat everyone as neutral via `form_of()`.
5. `fpldash/squad_builder.py` formulates 15-man squad selection as an integer program
   (PuLP + bundled CBC). The constraints are 2-5-5-3 position quotas, the budget, and a
   3-per-club cap. It also jointly picks the best formation-legal starting XI. It solves
   once per entry in `STRATEGIES` (different quality/value weightings) to get genuinely
   different squads instead of near-duplicates. Results are cached per budget. If
   `ml_predictions` can't train yet (pre-GW1, returns `{}`), it falls back to the FPL
   API's own estimate (`ep_next` → `ep_this` → last season's PPG).
6. `fpldash/league.py` holds pure functions over the cached bootstrap/fixtures payloads.
   They build the Premier League table, computed from the final scores in FPL fixtures,
   and per-gameweek fixture lists. "This week's" gameweek is the current GW until all
   of its matches are played, then the next one. FPL's event `finished` flag lags behind
   bonus processing, so it isn't used for this. Live scores are only as fresh as the
   30-min fixtures cache.
7. `fpldash/score_predictor.py` (`/api/predictions`) predicts match scores for the
   Table & Fixtures tab with a Poisson model.
   - Inputs: a team's attack and defence come from its players' summed xG per match
     (`get_event_live()` again), blended with real goals and time-decayed.
   - Backtest: every played GW is predicted from earlier weeks only.
   - Calibration: the last 3 GWs set the xG weight, the home/away goal scales and a draw
     margin.
   - Forecast: upcoming fixtures use the calibrated model, and the next GW also
     discounts injured attackers.
   - Output: `past` holds the out-of-sample predictions for played matches, `upcoming`
     the forecasts. Both are keyed by fixture id.
8. `fpldash/mini_league.py` builds the Mini League report for a classic league:
   standings, then for every manager `entry/{id}/history/` and the captain from
   `entry/{id}/event/{gw}/picks/` for every GW, scored with `event/{gw}/live/`. That's
   roughly managers × GWs requests (capped at `MAX_MANAGERS`), fetched in parallel.
   Responses for *finished* GWs are cached permanently because they never change.
   Everything else uses the usual 30-min TTL. `build_weeks` / `build_awards` / `build_chips` / `build_insights` /
   `build_records` are pure and tested without the network.
   The same module also serves `/api/captaincy`, the worldwide captain split. FPL has no
   endpoint for that distribution, so it's *estimated* by sampling ~400 managers
   evenly across the overall league (id 314). FPL throttles to ~10 req/s, so a sample
   takes ~30–45 s. It runs once per GW in a background thread (picks lock at the
   deadline), and the endpoint returns `{"status": "pending"}` until it's done, so the
   frontend polls.
9. `fpldash/h2h.py` (`/api/h2h?id=&entry=`) feeds the Mini League tab's head-to-head
   section. It reuses `mini_league._get_json` to read two things:
   - the H2H league standings
   - every page of `leagues-h2h-matches`, which holds the whole season's fixtures. A match
     counts as played once FPL sets its win/draw/loss flags.

   The pure `build_h2h` derives:
   - points against, form and streaks
   - "luck": real wins minus all-play wins
   - five headline stat cards
   - the latest GW's results
   - the manager's next opponent
10. `fpldash/transfers.py` suggests up to 5 transfers for a manager (`/api/transfers?id=`).
   Each player's xPts over the next 3 GWs is ML predicted score × FDR factor ×
   chance of playing. A swap's gain is the change in `squad_value()`: the best
   formation-legal XI, plus the captain, plus the bench at 0.1 weight. Swaps are
   picked greedily so the set is valid together (no double buys, max 3 per club).
   Each swap is priced against the current bank only, and incoming players need
   regular minutes. The public API has no selling prices, so budgets use current
   prices.
11. `fpldash/views.py` is kept thin. Each `api_*` view builds data via the modules above
   and returns `JsonResponse`. Business logic beyond request parsing and error wrapping
   doesn't belong here. A few views call the FPL API directly and are **uncached**:
   - `/api/myteam` (optional `?id=` for any manager, default `FPL_TEAM_ID`) calls
     `entry/{id}/event/{gw}/picks/`.
   - `/api/player-summary/<id>` calls `element-summary`.
   - `/api/pricechanges` tries three sources in order: official X API (needs the
     token), Nitter RSS mirrors, then a Twitter syndication endpoint scrape.
     `/api/pricechanges_fpl` instead derives changes from bootstrap `cost_change_event`.
12. The frontend is a single page: `fpldash/templates/fpldash/index.html` (markup plus
   most of the JS inline), `static/fpldash/polygon.js`, `static/fpldash/mini_league.js`,
   `static/fpldash/transfers.js` and `static/fpldash/style.css`. It uses jQuery, DataTables, Bootstrap 5 and Chart.js
   via CDN, with no build step. A left **My Squad** sidebar (team-ID input, resizable)
   sits beside these main tabs:
   - Player Stats (`/api/data`)
   - GW Forecast (`/api/forecast`); clicking a row opens the Player Stats modal
   - Polygon Filter: a radar chart whose metrics are read dynamically from `/api/data`,
     with no hardcoded whitelist, and per-metric min→max axes
   - Squad Builder (`/api/squad-builder`)
   - Transfers (`/api/transfers`, for the team ID saved in My Squad)
   - Table & Fixtures (`/api/table` beside `/api/fixtures?gw=`, with `/api/predictions`
     laid over each fixture)
   - Mini League (`/api/mini-league` plus `/api/captaincy` and `/api/h2h`), an animated report

   A right rail (Price Changes / Smart Picks) shows only alongside Player Stats. Tabs
   other than Player Stats load lazily on first open via `ensure*Loaded()` hooks in
   `setupTabs()` and the mobile `setupMobileNav()` `tabMap`. A new tab must be wired into
   both, plus the `.mobile-nav` buttons. `/#<tab>` deep-links to a tab (`#fixtures` is an
   alias for `#table`). Static asset URLs carry a `?v=N` cache-buster, so bump it when
   you edit a CSS/JS file. All server communication is plain `fetch()` to the `api_*`
   endpoints.

Because nothing is persisted, correctness work is almost always about the
transform/scoring logic (`fpl_data.py`, `forecast.py`, `ml_predictions.py`,
`squad_builder.py`, `transfers.py`, `recent_form.py`, `league.py`, `score_predictor.py`,
`mini_league.py`, `h2h.py`) or about cache TTL/threading. Most of these modules split a
pure builder that takes payloads (`build_*`, `compute_*`, `suggest_transfers`,
`predict`) from a thin `get_*` that fetches.

`fpldash/tests.py` covers this logic with no real network calls:
- a page smoke test
- cache tests with `requests.get` mocked
- ILP squad-legality tests against a small synthetic bootstrap fixture
- tests for the pure builders against hand-built payloads

Views are tested with the builder function patched at `fpldash.views.<name>`.
Patch `get_recent_form` wherever the code under test calls it, e.g.
`fpldash.squad_builder.get_recent_form`. It swallows errors, so a missing patch won't
fail the test, but it silently hits the real FPL API. `DEBUG` defaults to `False`, which turns on `SECURE_SSL_REDIRECT`,
so view tests need `@override_settings(SECURE_SSL_REDIRECT=False)` or the test client
only gets a 301. There are no JS tests.
