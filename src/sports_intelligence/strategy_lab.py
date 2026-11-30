"""Parallel, isolated zero-real-money strategy accounts with public-domain football data.

Research designs are fixed BEFORE observing the parallel run's results. Comparisons
on a shared historical window are EXPLORATORY, not a held-out strategy-selection test.
No historical ROI is calculated from nonexistent or post-match odds.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import math
from collections import defaultdict
from pathlib import Path
from zoneinfo import ZoneInfo

from .feeds import fetch_text, SCOREBOARDS, fetch_espn
from .football import FootballElo, canonical
from .poisson import FootballPoisson
from .metrics import brier, log_loss, no_vig
from .scanner import capture_scoreboards, unpack_scoreboard, parse_iso
from .custom_strategies import (
    ORIGINAL_NAMES, CUSTOM_NAMES, ALL_NAMES, REFERENCE_NAMES, FREQUENCY_NAMES, RULES,
    experimental_forecasts, accepts_candidate,
)
from .strategy_registry import ensure_registry, verify_prior_accounts
from .portfolio_controls import prediction_signal,PaperRiskBook, conservative_expected_value, audit_ledgers, market_activity
from .daily_reference import select_daily_reference
from .activity_policy import MIN_DAILY_ENTRIES,MAX_DAILY_ENTRIES,NEW_STAKE_FRACTION,daily_entry_stake
from .odds_provider import attach_cached_odds

UTC = dt.timezone.utc
PORTUGAL = ZoneInfo("Europe/Lisbon")
SOURCE = "https://raw.githubusercontent.com/openfootball/football.json/master"
LEAGUE_CODES = {
    "epl": "en.1",
    "la_liga": "es.1",
    "bundesliga": "de.1",
    "serie_a": "it.1",
    "ligue_1": "fr.1",
}
SEASONS = tuple(f"{y}-{(y+1)%100:02d}" for y in range(2021, 2027))
STRATEGIES = ALL_NAMES
INITIAL_BANKROLL_EUR = 1000.0
EVALUATION_FROM = dt.date(2024, 8, 1)
WARMUP = 100
PAPER_STAKE_FRACTION = NEW_STAKE_FRACTION
MAX_PAPER_EXPOSURE_FRACTION = 0.02
EDGE_MINIMUM = 0.04
EV_MINIMUM = 0.02
MIN_DAILY_ENTRIES_TARGET_PER_ACCOUNT = MIN_DAILY_ENTRIES
MAX_DAILY_ENTRIES_PER_ACCOUNT = MAX_DAILY_ENTRIES

# Exact-name aliases only. Unrecognized club names are NOT guessed/fuzzy-matched.
ALIASES = {
    "liverpool fc": "liverpool", "arsenal fc": "arsenal", "chelsea fc": "chelsea",
    "manchester city fc": "manchester city", "manchester united fc": "manchester united",
    "tottenham hotspur fc": "tottenham hotspur", "west ham united fc": "west ham united",
    "newcastle united fc": "newcastle united", "brighton hove albion fc": "brighton hove albion",
    "nottingham forest fc": "nottingham forest", "crystal palace fc": "crystal palace",
    "everton fc": "everton", "brentford fc": "brentford", "fulham fc": "fulham",
    "aston villa fc": "aston villa", "afc bournemouth": "afc bournemouth",
    "leicester city fc": "leicester city", "southampton fc": "southampton",
    "ipswich town fc": "ipswich town", "leeds united fc": "leeds united",
    "wolverhampton wanderers fc": "wolverhampton wanderers", "wolves": "wolverhampton wanderers",
    "burnley fc": "burnley", "sunderland afc": "sunderland",
    "coventry city fc": "coventry city", "hull city afc": "hull city",
}

def team_name(name: str) -> str:
    key = canonical(name)
    return ALIASES.get(key, key)


def openfootball_matches(payload: dict, league: str, cutoff: dt.date) -> list[dict]:
    """Read completed match scores only; reject any event on/after cutoff date."""
    if not isinstance(payload, dict) or not isinstance(payload.get("matches"), list):
        raise ValueError("Unexpected OpenFootball JSON")
    out = []
    for row in payload["matches"]:
        try:
            date = dt.date.fromisoformat(str(row["date"])[:10])
            if date >= cutoff:
                continue
            score = row.get("score")
            if isinstance(score, dict):
                score = score.get("ft")
            if not isinstance(score, list) or len(score) != 2 or any(
                type(x) is not int or x < 0 for x in score
            ):
                continue
            home, away = team_name(row["team1"]), team_name(row["team2"])
            if not home or not away or home == away:
                continue
            out.append({"date": date, "league": league, "home": home, "away": away,
                        "goals_home": score[0], "goals_away": score[1], "odds": None})
        except (KeyError, TypeError, ValueError):
            continue
    return out


def collect_openfootball(cutoff: dt.date, fetcher=fetch_text,
                         seasons=SEASONS, leagues=LEAGUE_CODES) -> tuple[dict, dict]:
    by_league = {}
    provenance = []
    failures = []
    for league, code in leagues.items():
        matches = {}
        for season in seasons:
            url = f"{SOURCE}/{season}/{code}.json"
            try:
                raw, metadata = fetcher(url)
                data = openfootball_matches(json.loads(raw), league, cutoff)
                for m in data:
                    key = (m["date"], m["home"], m["away"])
                    matches[key] = m
                provenance.append({"league": league, "season": season, "count": len(data),
                                   "url": url, "sha256": metadata.get("sha256")})
            except Exception as exc:
                failures.append({"league": league, "season": season, "error": type(exc).__name__})
        by_league[league] = sorted(matches.values(), key=lambda m: (m["date"], m["home"], m["away"]))
    return by_league, {"license": "OpenFootball CC0/public domain",
                       "attribution": "https://github.com/openfootball/football.json",
                       "sources": provenance, "failures": failures,
                       "matches_per_league": {league: len(x) for league, x in by_league.items()}}


def make_models() -> dict:
    return {
        "ELO_STANDARD": FootballElo(k=20, home_advantage=65, draw_probability=0.26),
        "ELO_DYNAMIC": FootballElo(k=36, home_advantage=65, draw_probability=0.26),
        "POISSON_SHRINK": FootballPoisson(prior_games=8),
        "DIXON_COLES_LOW": FootballPoisson(prior_games=8),
        "ELO_POISSON_BLEND": None,
        **{name: None for name in CUSTOM_NAMES + REFERENCE_NAMES + FREQUENCY_NAMES},
    }


def dc_adjusted(poisson: FootballPoisson, home: str, away: str,
                rho: float = -0.07) -> tuple[float, float, float]:
    """Fixed low-score Dixon–Coles tau correction; rho not fitted to test window.

    This is a DC-inspired sensitivity strategy, NOT the full optimized DC MLE.
    """
    h, a = team_name(home), team_name(away)
    hs = poisson.home.get(h)
    as_ = poisson.away.get(a)
    from .poisson import TeamCounts
    hs = hs or TeamCounts()
    as_ = as_ or TeamCounts()
    lh = poisson.smooth(poisson.league_home_goals, poisson.league_games, poisson.home_prior, 20)
    la = poisson.smooth(poisson.league_away_goals, poisson.league_games, poisson.away_prior, 20)
    ah = poisson.smooth(hs.scored, hs.matches, lh, poisson.prior_games) / lh
    dh = poisson.smooth(hs.conceded, hs.matches, la, poisson.prior_games) / la
    aa = poisson.smooth(as_.scored, as_.matches, la, poisson.prior_games) / la
    da = poisson.smooth(as_.conceded, as_.matches, lh, poisson.prior_games) / lh
    mu_h = min(4.5, max(.25, lh * ah * da))
    mu_a = min(4.5, max(.25, la * aa * dh))
    p_h, p_a = poisson.poisson_pmf(mu_h), poisson.poisson_pmf(mu_a)
    # Fixed DC tau(x,y) for (0,0), (0,1), (1,0), (1,1).
    corrections = {(0, 0): 1 - mu_h * mu_a * rho,
                   (0, 1): 1 + mu_h * rho,
                   (1, 0): 1 + mu_a * rho,
                   (1, 1): 1 - rho}
    values = [0., 0., 0.]
    for i, pi in enumerate(p_h):
        for j, pj in enumerate(p_a):
            factor = corrections.get((i, j), 1.)
            if factor < 0:
                raise ValueError("Negative Dixon-Coles tau")
            values[0 if i > j else (1 if i == j else 2)] += pi * pj * factor
    total = sum(values)
    return tuple(x / total for x in values)


def predictions(models: dict, home: str, away: str,
                market_no_vig=None) -> dict:
    elo = models["ELO_STANDARD"].predict(home, away)
    quick = models["ELO_DYNAMIC"].predict(home, away)
    poisson = models["POISSON_SHRINK"].predict(home, away)
    dc = dc_adjusted(models["DIXON_COLES_LOW"], home, away)
    ensemble = tuple((a + b) / 2 for a, b in zip(elo, poisson))
    base = dict(zip(ORIGINAL_NAMES, (elo, quick, poisson, dc, ensemble)))
    base.update(experimental_forecasts(base, market_no_vig))
    return base


def update_all(models: dict, match: dict) -> None:
    for name in STRATEGIES:
        model = models[name]
        if model is not None:
            model.update(match)


def historical_comparison(matches_by_league: dict, learning=None) -> tuple[dict, dict]:
    league_models, stats = {}, {}
    for league, matches in matches_by_league.items():
        models = make_models()
        daily = defaultdict(list)
        for m in matches:
            daily[m["date"]].append(m)
        tracked = {name: {"n": 0, "brier_sum": 0., "log_sum": 0.,
                          "bench_brier_sum": 0., "bench_log_sum": 0., "by_season": {}} for name in STRATEGIES}
        trained = 0
        for day in sorted(daily):
            games = daily[day]
            for m in games:
                if learning is not None and min(models['ELO_STANDARD'].played.get(m['home'],0), models['ELO_STANDARD'].played.get(m['away'],0))>=8:
                    from .historical_learning import event_key
                    outcome=0 if m['goals_home']>m['goals_away'] else 1 if m['goals_home']==m['goals_away'] else 2
                    for family,p in predictions(models,m['home'],m['away']).items():
                        if p is not None:
                            learning.add(family,league,'1X2',day,event_key(day,m['home'],m['away']),p,outcome)
                if trained < WARMUP or day < EVALUATION_FROM:
                    continue
                o = 0 if m["goals_home"] > m["goals_away"] else (
                    1 if m["goals_home"] == m["goals_away"] else 2)
                row_preds = predictions(models, m["home"], m["away"])
                # 1/3 null benchmark is not a market benchmark. Keep separate.
                for name, p in row_preds.items():
                    if p is None:
                        continue  # market anchored has NO historical price, do not fabricate one
                    if name == "DISAGREEMENT_VETO":
                        votes = [row_preds[k] for k in
                                 ("ELO_STANDARD", "ELO_DYNAMIC", "POISSON_SHRINK", "DIXON_COLES_LOW")]
                        choice = max(range(3), key=lambda i: p[i])
                        if (min(models["ELO_STANDARD"].played.get(m["home"], 0),
                                models["ELO_STANDARD"].played.get(m["away"], 0)) < 16 or
                            sum(max(range(3), key=lambda i: v[i]) == choice for v in votes) < 3 or
                            max(v[choice] for v in votes) - min(v[choice] for v in votes) > .12):
                            continue
                    stat = tracked[name]
                    stat["n"] += 1
                    stat["brier_sum"] += brier(p, o)
                    stat["log_sum"] += log_loss(p, o)
                    stat["bench_brier_sum"] += 2 / 3
                    stat["bench_log_sum"] += math.log(3)
                    season = str(day.year if day.month >= 8 else day.year-1)
                    sub = stat["by_season"].setdefault(season, {"n": 0, "brier_sum": 0., "log_sum": 0.})
                    sub["n"] += 1
                    sub["brier_sum"] += brier(p, o)
                    sub["log_sum"] += log_loss(p, o)
            for m in games:
                update_all(models, m)
            trained += len(games)
        league_models[league] = models
        stats[league] = tracked
    aggregate = {}
    for name in STRATEGIES:
        rows = [s[name] for s in stats.values()]
        n = sum(x["n"] for x in rows)
        aggregate[name] = {
            "n": n,
            "brier": round(sum(x["brier_sum"] for x in rows) / n, 6) if n else None,
            "log_loss": round(sum(x["log_sum"] for x in rows) / n, 6) if n else None,
            "uniform_brier": round(2/3, 6),
            "uniform_log_loss": round(math.log(3), 6),
            "historical_roi": None,
            "historical_scope": ("UNAVAILABLE_NEEDS_POINT_IN_TIME_MARKET"
                                 if name == "MARKET_ANCHORED" else
                                 "CONDITIONAL_SUBSET_NOT_COMPARABLE_DIRECTLY"
                                 if name == "DISAGREEMENT_VETO" else
                                 "FULL_RESEARCH_SAMPLE"),
            "reason_roi_unavailable": "Public-domain historical scores contain no contemporaneously recorded odds",
            "by_season": {
                season: {
                    "n": sum(v[name]["by_season"].get(season, {}).get("n", 0) for v in stats.values()),
                    "brier": (
                        round(sum(v[name]["by_season"].get(season, {}).get("brier_sum", 0) for v in stats.values()) /
                              sum(v[name]["by_season"].get(season, {}).get("n", 0) for v in stats.values()), 6)
                        if sum(v[name]["by_season"].get(season, {}).get("n", 0) for v in stats.values()) else None
                    ),
                    "log_loss": (
                        round(sum(v[name]["by_season"].get(season, {}).get("log_sum", 0) for v in stats.values()) /
                              sum(v[name]["by_season"].get(season, {}).get("n", 0) for v in stats.values()), 6)
                        if sum(v[name]["by_season"].get(season, {}).get("n", 0) for v in stats.values()) else None
                    ),
                }
                for season in sorted({t for v in stats.values() for t in v[name]["by_season"]})
            },
            "by_league": {league: {"n": s[name]["n"],
                                "brier": round(s[name]["brier_sum"] / s[name]["n"], 6) if s[name]["n"] else None,
                                "log_loss": round(s[name]["log_sum"] / s[name]["n"], 6) if s[name]["n"] else None}
                          for league, s in stats.items()},
        }
    return league_models, aggregate


def read_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf8").splitlines() if line.strip()]


def save_jsonl(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    # Temp + replace avoids truncated ledgers if worker is interrupted.
    temp = path.with_name(path.name + ".tmp")
    temp.write_text("".join(json.dumps(r, ensure_ascii=False, sort_keys=True) + "\n" for r in rows), encoding="utf8")
    temp.replace(path)


def result_index(events: list[dict]) -> dict:
    return {e["id"]: e["final"] for e in events if e["completed"] and e["final"]}


def score_settlement(selection: int, outcome: int) -> bool:
    return selection == outcome


def build_accounts(root: Path, match_finals: dict, now: dt.datetime) -> tuple[dict, dict]:
    accounts = {}
    counts = {"settled_this_run": 0}
    for name in STRATEGIES:
        path = root / "data" / "strategy_ledgers" / (name.lower() + ".jsonl")
        rows = read_jsonl(path)
        seen = set()
        for record in rows:
            if record["id"] in seen:
                raise ValueError("Duplicate strategy ledger ID")
            seen.add(record["id"])
            if record.get("status") != "OPEN":
                continue
            outcome = match_finals.get(record["event_id"])
            if outcome is None or parse_iso(record["start_utc"]) > now:
                continue
            typed_market = record.get("market_spec")
            if typed_market:
                from .market_catalog import outcome_for_spec
                index=outcome_for_spec(typed_market,outcome)
                if index is None:continue
                if index=="VOID":
                    record.update(status="VOID",settlement_utc=now.isoformat(),pnl_eur=0.0)
                    counts["settled_this_run"]+=1
                    continue
            else:index = outcome["outcome"]
            selected = record["selection_index"]
            p = record["probabilities"]
            if (len(p) not in (2, 3) or len(p) != len(record["odds"])
                or selected not in range(len(p))):
                continue
            # Moneyline has no draw selection: a drawn NFL result voids the
            # paper bet rather than converting it into a phantom loss.
            if not typed_market and len(p) == 2 and index == 1 and record.get("sport") == "nfl":
                record["status"] = "VOID"
                record["settlement_utc"] = now.isoformat()
                record["observed_outcome"] = index
                record["pnl_eur"] = 0.0
                counts["settled_this_run"] += 1
                continue
            if not typed_market and len(p) == 2:
                # ESPN 1X2 indices: 0 home, 1 draw, 2 away. NHL ML includes OT.
                if index == 1:
                    continue  # Non-NFL draw requires explicit market settlement rules.
                index = 0 if index == 0 else 1
            success = score_settlement(selected, index)
            stake = record["stake_eur"]
            pnl = round((record["odds"][selected] - 1) * stake if success else -stake, 4)
            record["status"] = "SETTLED"
            record["settlement_utc"] = now.isoformat()
            record["observed_outcome"] = index
            record["pnl_eur"] = pnl
            record["brier"] = round(brier(p, index), 6)
            record["log_loss"] = round(log_loss(p, index), 6)
            market = record.get("no_vig")
            if market and len(market) == len(p) and sum(market) > 0:
                normalized_market = [value / sum(market) for value in market]
                record["market_brier"] = round(brier(normalized_market, index), 6)
                record["market_log_loss"] = round(log_loss(normalized_market, index), 6)
            counts["settled_this_run"] += 1
        save_jsonl(path, rows)
        wins = sum(r.get("status") == "SETTLED" and r.get("pnl_eur", 0) > 0 for r in rows)
        losers = sum(r.get("status") == "SETTLED" and r.get("pnl_eur", 0) < 0 for r in rows)
        pnl = sum(r.get("pnl_eur", 0) for r in rows if r.get("status") == "SETTLED")
        exposure = sum(r["stake_eur"] for r in rows if r.get("status") == "OPEN")
        stake_total = sum(r["stake_eur"] for r in rows if r.get("status") == "SETTLED")
        settled = [r for r in rows if r.get("status") == "SETTLED"]
        # Realised-only drawdown; pending positions are excluded until settlement.
        settled_by_start = sorted(settled, key=lambda r: (r.get("start_utc", ""), r["id"]))
        wealth = peak = INITIAL_BANKROLL_EUR
        worst_drawdown = 0.
        for completed in settled_by_start:
            wealth += completed["pnl_eur"]
            peak = max(peak, wealth)
            worst_drawdown = max(worst_drawdown, (peak - wealth) / peak)
        comparable = [r for r in settled if r.get("market_brier") is not None]
        accounts[name] = {
            "bankroll_initial_eur": INITIAL_BANKROLL_EUR,
            "bankroll_eur": round(INITIAL_BANKROLL_EUR + pnl, 4),
            "open_exposure_eur": round(exposure, 4),
            "pnl_eur": round(pnl, 4), "total_staked_settled_eur": round(stake_total, 4),
            "paper_wins": wins, "paper_losses": losers,
            "settled": len(settled),
            "voided": sum(r.get("status") == "VOID" for r in rows),
            "open": sum(r.get("status") == "OPEN" for r in rows),
            "yield_percent": round(100 * pnl / stake_total, 4) if stake_total else None,
            "return_on_initial_bank_percent": round(100 * pnl / INITIAL_BANKROLL_EUR, 4),
            "max_settled_drawdown_percent": round(worst_drawdown * 100, 4),
            "brier": round(sum(r["brier"] for r in settled) / len(settled), 6) if settled else None,
            "log_loss": round(sum(r["log_loss"] for r in settled) / len(settled), 6) if settled else None,
            "benchmark_n": len(comparable),
            "market_brier": round(sum(r["market_brier"] for r in comparable) / len(comparable), 6) if comparable else None,
            "market_log_loss": round(sum(r["market_log_loss"] for r in comparable) / len(comparable), 6) if comparable else None,
            "status": "EXPERIMENTAL_PAPER_ONLY",
        }
    return accounts, counts


def open_accounts(root: Path, models: dict, events: list[dict], now: dt.datetime,
                  registry: dict | None = None, diagnostics: dict | None = None,
                  risk: PaperRiskBook | None = None, learning=None, admission=None, selection_experiment=None) -> tuple[dict, dict]:
    """Optional experimental paper entries; each account independently limits exposure.

    Only model probabilities and pre-game timestamped quotes are eligible.
    Correlated portfolios are intentionally reported separately, not combined.
    """
    from .admission_validation import AdmissionValidation
    admission = admission or AdmissionValidation(root,now)
    risk = risk or PaperRiskBook(root)
    account_stats = {}
    added = defaultdict(int)
    rejected = defaultdict(int)
    for name in STRATEGIES:
        path = root / "data" / "strategy_ledgers" / (name.lower() + ".jsonl")
        rows = read_jsonl(path)
        if name in REFERENCE_NAMES or name in FREQUENCY_NAMES:
            account_stats[name] = {"new_entries": 0, "total_records": len(rows)}
            continue
        if registry and now < parse_iso(registry[name]["created_utc"]):
            account_stats[name] = {"new_entries": 0, "total_records": len(rows)}
            continue
        bank = INITIAL_BANKROLL_EUR + sum(r.get("pnl_eur", 0) for r in rows if r.get("status") == "SETTLED")
        exposure = sum(r["stake_eur"] for r in rows if r.get("status") == "OPEN")
        today_count = sum(parse_iso(r["forecast_utc"]).astimezone(PORTUGAL).date() == now.astimezone(PORTUGAL).date() for r in rows)
        seen_events = {r["event_id"] for r in rows}
        for e in events:
            if e["sport"] not in models or e["status"] != "pre" or not (now < parse_iso(e["start_utc"]) <= now + dt.timedelta(hours=48)):
                continue
            quote = e.get("quote")
            if not quote or not quote.get("quote_timestamp_available") or quote.get("market") != "1X2":
                rejected["missing_timestamped_odds"] += 1
                continue
            if int(quote.get("bookmaker_count") or 0) < 2:
                rejected["insufficient_independent_bookmakers"] += 1
                continue
            if len(quote.get("decimal", [])) != 3 or len(quote.get("no_vig", [])) != 3:
                continue
            # Never accept a feed merely claiming to have timestamps. Demand
            # all three actual bookmaker selection quote timestamps.
            timestamps = quote.get("best_book_updates")
            if not isinstance(timestamps, list) or len(timestamps) != 3:
                continue
            try:
                age_hours = [(now - parse_iso(t)).total_seconds()/3600 for t in timestamps]
                prices = [float(x) for x in quote["decimal"]]
                market = [float(x) for x in quote["no_vig"]]
                if (any(not math.isfinite(x) or x <= 1 for x in prices) or
                    any(not math.isfinite(x) or x <= 0 for x in market) or
                    abs(sum(market) - 1) > .001 or
                    any(age < 0 or age > 12 for age in age_hours)):
                    continue
            except (ValueError, TypeError):
                continue
            league_models = models[e["sport"]]
            home, away = team_name(e["home"]), team_name(e["away"])
            base = league_models["ELO_STANDARD"]
            if base.played.get(home, 0) < 8 or base.played.get(away, 0) < 8:
                rejected["insufficient_history"] += 1
                continue
            all_forecasts = predictions(league_models, home, away, market)
            p = all_forecasts[name]
            if p is None:
                continue
            learning_evidence = None
            if learning is not None:
                p,learning_evidence=learning.apply(name,e['sport'],'1X2',p,wallet=name)
            admission.observe(name,e,p,quote,learning_evidence)
            if selection_experiment is not None:
                selection_experiment.observe(name,e,p,quote,sample_min=min(base.played.get(home,0),base.played.get(away,0)),source='ORIGINAL_STRATEGY',learning=learning_evidence)
            if e['id'] in seen_events or today_count>=MAX_DAILY_ENTRIES_PER_ACCOUNT:continue
            admission_evidence=admission.decision(name,e['sport'],'1X2',learning_evidence)
            if not admission_evidence['eligible_for_paper']:
                rejected['awaiting_prospective_market_validation']+=1
                continue
            diffs = [a-b for a,b in zip(p, market)]
            from .selection_policy import selection_trace
            trace = selection_trace(p,market,prices)
            choice = trace['selected_index']
            ev = p[choice] * prices[choice] - 1
            if name in RULES:
                if not accepts_candidate(
                    name, choice, all_forecasts,
                    min(base.played.get(home, 0), base.played.get(away, 0)),
                    diffs[choice], ev, max(age_hours),
                    int(quote.get("bookmaker_count") or 0)):
                    continue
            elif diffs[choice] < EDGE_MINIMUM or ev < EV_MINIMUM:
                rejected["insufficient_edge_or_ev"] += 1
                continue
            sample_min = min(base.played.get(home, 0), base.played.get(away, 0))
            # A positive point estimate alone is not sufficient. This is a
            # deliberately conservative sensitivity check, NOT a calibrated CI.
            if conservative_expected_value(p[choice], prices[choice], sample_min) < .01:
                rejected["uncertain_value"] += 1
                continue
            stake = daily_entry_stake(bank, exposure, today_count)
            if stake < 1:
                rejected["too_small_stake"] += 1
                continue
            stake = risk.reserve(e["id"], stake,signal_key=prediction_signal(e["id"],"1X2",name,choice))
            if stake == 0:
                rejected["aggregate_risk_limit"] += 1
                continue
            record_id = hashlib.sha256(f"{name}|{e['id']}".encode()).hexdigest()[:14]
            r = {
                "id": "PLAB-" + record_id,
                "strategy": name, "event_id": e["id"], "sport": e["sport"],
                "home": e["home"], "away": e["away"], "start_utc": e["start_utc"],
                "forecast_utc": now.isoformat(), "market": "1X2",
                "probabilities": list(p), "admission_evidence":admission_evidence,
                "no_vig": quote["no_vig"], "odds": quote["decimal"],
                "selection_trace":trace, "selection_index": choice, "edge_pp": round(diffs[choice]*100, 4),
                "price_source": quote.get("provider"),
                "bookmakers": quote.get("bookmakers"),
                "book_quote_updates_utc": quote.get("best_book_updates"),
                "stake_eur": stake, "status": "OPEN",
                "model_status": "EXPERIMENTAL_UNCALIBRATED",
                "strategy_version": RULES.get(name, {}).get("version", "legacy-1.0.0"),
                "strategy_registered_utc": registry[name]["created_utc"] if registry else None,
                "selection_expected_value": round(ev, 7),
                "conservative_expected_value": round(conservative_expected_value(p[choice], prices[choice], sample_min), 7),
                "uncertainty_calibrated": False,
                "sizing_note": "First 5 qualified daily entries: 0.10% virtual bank (minimum EUR 1, capped at 0.25%); then 0.25%. Max 2% exposure; execution unconfirmed.",
            }
            if learning_evidence is not None:r['historical_learning']=learning_evidence
            rows.append(r)
            seen_events.add(e["id"])
            added[name] += 1
            today_count += 1
            exposure += stake
        save_jsonl(path, rows)
        account_stats[name] = {"new_entries": added[name], "total_records": len(rows)}
    if diagnostics is not None:
        diagnostics.update(rejected)
    return account_stats, {name: count for name, count in added.items() if count > 0}


def enrich_pending_statistics(root: Path, finals: dict, now: dt.datetime, enricher=None) -> dict:
    """Fetch each final boxscore once, even when many wallets share the game."""
    if enricher is None:
        from .market_catalog import enrich_final
        enricher = enrich_final
    pending = {}
    for strategy in STRATEGIES:
        path = root / "data" / "strategy_ledgers" / (strategy.lower() + ".jsonl")
        for row in read_jsonl(path):
            spec = row.get("market_spec") or {}
            if (row.get("status") == "OPEN" and spec.get("metric", "goals") != "goals"
                    and row["event_id"] in finals and parse_iso(row["start_utc"]) <= now):
                pending.setdefault(row["event_id"], row)
    from .selection_experiment import JOURNAL
    from .admission_validation import read_rows
    experiment_rows=read_rows(root/JOURNAL)
    resolved={r['forecast_id'] for r in experiment_rows if r['kind']=='SETTLEMENT'}
    for row in experiment_rows:
        spec=row.get('market_spec') or {}
        if (row['kind']=='FORECAST' and row['id'] not in resolved and spec.get('metric','goals')!='goals'
                and row['event_id'] in finals and parse_iso(row['start_utc'])<=now):
            pending.setdefault(row['event_id'],row)
    errors = []
    for event_id, row in pending.items():
        try:
            event = {key: row[key] for key in ("sport", "home", "away")}
            event.update(id=event_id, final=finals[event_id])
            finals[event_id] = enricher(event)["final"]
        except Exception as exc:
            errors.append({"event_id": event_id, "reason": type(exc).__name__})
    return {"lookups": len(pending), "errors": errors}


def run_strategy_lab(root: Path, now: dt.datetime, fetcher=fetch_text,
                     discover=capture_scoreboards, clock=None) -> dict:
    if now.tzinfo is None:
        raise ValueError("now must be timezone aware")
    now = now.astimezone(UTC)
    clock = clock or (lambda:dt.datetime.now(UTC))
    registry = ensure_registry(root, now, STRATEGIES)
    verify_prior_accounts(root, registry)
    matches, provenance = collect_openfootball(now.date(), fetcher)
    from .historical_learning import HistoricalLearning
    from .admission_validation import AdmissionValidation
    admission=AdmissionValidation(root,now)
    from .selection_experiment import SelectionExperiment
    selection_experiment=SelectionExperiment(root,now,clock=clock)
    learning=HistoricalLearning(root,now)
    models, historical = historical_comparison(matches,learning)
    # Includes yesterday/today/future fixtures; only completed final statuses settle.
    events, coverage = discover(now, sports=SCOREBOARDS,
                                future_days=2, need_yesterday=True)
    from . import in_play
    in_play_path = root / in_play.JOURNAL
    in_play_rows = read_jsonl(in_play_path)
    in_play_new, in_play_diagnostics = in_play.collect(
        events, models, {r["event_id"] for r in in_play_rows}, now.date(), team_name, fetcher=fetcher
    )
    in_play_results = {e["id"]: e for e in events if e["completed"]}
    archive_path = root / "data" / "odds_cache_v3.json"
    if archive_path.exists():
        cache = json.loads(archive_path.read_text(encoding="utf8"))
        attach_cached_odds(events, cache.get("snapshots", {}), now)
    # Retrieve confirmed results for ALL outstanding frozen rows, not only yesterday.
    from . import market_price_research
    price_rows = read_jsonl(root / market_price_research.JOURNAL)
    pending = dict.fromkeys(market_price_research.pending(price_rows), True)
    for strategy in STRATEGIES:
        for r in read_jsonl(root / "data" / "strategy_ledgers" / (strategy.lower() + ".jsonl")):
            if r.get("status") == "OPEN" and parse_iso(r["start_utc"]) <= now:
                pending[(r["sport"], parse_iso(r["start_utc"]).date())] = True
    for league,day in admission.pending():pending[(league,day)]=True
    for league,day in selection_experiment.pending():pending[(league,day)]=True
    from .player_context import pending as pending_player_context
    for league,day in pending_player_context(root):pending[(league,day)]=True
    for league, day in in_play.pending(in_play_rows):
        pending[(league, day)] = True
    finals = result_index(events)
    for (league, day) in sorted(pending):
        if not (dt.timedelta(0) <= now - dt.datetime.combine(day, dt.time(), UTC) <= dt.timedelta(days=30)):
            continue
        try:
            result, _ = fetch_espn(SCOREBOARDS[league], day)
            for record in unpack_scoreboard(result, league, now):
                if record["completed"] and record["final"]:
                    finals[record["id"]] = record["final"]
                    in_play_results[record["id"]] = record
        except Exception as exc:
            print("Settlement lookup failed", league, day.isoformat(), type(exc).__name__, flush=True)
    new_in_play_results = in_play.finish(in_play_rows, in_play_results, clock())
    if in_play_new or new_in_play_results:
        in_play_rows.extend(in_play_new + new_in_play_results)
        save_jsonl(in_play_path, in_play_rows)
    missing_final_ids = sorted({row["event_id"] for name in STRATEGIES for row in read_jsonl(root / "data" / "strategy_ledgers" / (name.lower() + ".jsonl")) if row.get("status") == "OPEN" and parse_iso(row["start_utc"]) <= now and row["event_id"] not in finals})
    admission.reconcile(finals)
    stat_settlement = enrich_pending_statistics(root, finals, now)
    selection_experiment.reconcile(finals)
    before, settle_counts = build_accounts(root, finals, now)
    from .research_pipeline import read_journal, reconcile, run_research
    research_settlement_result = reconcile(root, read_journal(root), events, now)
    from .runtime_freshness import freshness
    import os
    runtime = freshness(root, now, lab_asof=now.isoformat())
    runtime['scanner_recovery_outcome'] = os.getenv('V3_SCANNER_RECOVERY_OUTCOME','not_requested')
    risk = PaperRiskBook(root, allow_new_entries=not runtime['needs_scanner'])
    price_report = market_price_research.run(root, events, finals, now, price_rows,
                                             can_open=not runtime["needs_scanner"])
    market_research = run_research(root, events, models, now, risk, football_history=matches,
                                   previous_settlement_result=research_settlement_result,collect_team_stats=True,learning=learning,selection_experiment=selection_experiment)
    from .auxiliary_portfolios import open_auxiliary_markets
    # Give qualified non-winner opportunities room before winner selections
    # consume daily slots and shared exposure. All original gates still apply.
    auxiliary_first = open_auxiliary_markets(root, events, now, registry, risk,market_scope='non_winner',admission=admission,learning=learning)
    rejected = {}
    additions, entry_counts = open_accounts(root, models, events, now, registry=registry, diagnostics=rejected, risk=risk,learning=learning,admission=admission,selection_experiment=selection_experiment)
    for name,count in auxiliary_first.items():entry_counts[name]=entry_counts.get(name,0)+count
    from .frequency_paper import run_frequency_strategies
    frequency_results = run_frequency_strategies(root, models, events, now, registry, risk=risk,learning=learning,admission=admission)
    for name,result in frequency_results.items():
        if result['new_entries']:entry_counts[name]=entry_counts.get(name,0)+result['new_entries']
    daily_reference = select_daily_reference(root, events, now, registry, risk=risk,learning=learning)
    if daily_reference["new_entries"]:
        entry_counts["MARKET_DAILY_REFERENCE"] = entry_counts.get("MARKET_DAILY_REFERENCE",0)+daily_reference["new_entries"]
    auxiliary = open_auxiliary_markets(root, events, now, registry, risk,market_scope='moneyline',admission=admission,learning=learning)
    for name,count in auxiliary.items(): entry_counts[name]=entry_counts.get(name,0)+count
    from .daily_paper_minimum import run_daily_paper_minimum
    from .player_context import run as run_player_context
    player_context=run_player_context(root,events,list(selection_experiment.current_forecasts.values()),
        finals,now,selection_experiment,fetcher=fetcher,clock=clock)
    from .research_pipeline import paper_state
    from .research_pipeline import atomic_json
    daily_minimum=run_daily_paper_minimum(root,events,list(selection_experiment.current_forecasts.values()),
        now,registry,risk,clock=clock)
    for name,count in daily_minimum['new_entries'].items():entry_counts[name]=entry_counts.get(name,0)+count
    # Refresh summary counters after the separate daily research positions.
    current_research_rows=read_journal(root)
    current_f=[r for r in current_research_rows if r['kind']=='FORECAST']
    current_s=[r for r in current_research_rows if r['kind']=='SETTLEMENT']
    current_settled={r['forecast_id'] for r in current_s}
    market_research.update(experimental_account=paper_state(current_research_rows),
        forecasts_total=len(current_f),zero_stake_forecasts=sum(r['stake_eur']==0 for r in current_f),
        open_observations=sum(r['id'] not in current_settled and r['stake_eur']==0 for r in current_f),
        new_forecasts=market_research['new_forecasts']+daily_minimum['new_entries'].get('EXPERIMENTAL_MULTI_MARKET',0))
    after, _ = build_accounts(root, {}, now)
    # Count the TRUE number of unique events forecast on this Lisbon calendar day,
    # not duplicated strategy picks on the same match.
    activity_rows = [
        r for strategy in STRATEGIES
        for r in read_jsonl(root / "data" / "strategy_ledgers" / (strategy.lower() + ".jsonl"))
        if parse_iso(r["forecast_utc"]).astimezone(PORTUGAL).date()
        == now.astimezone(PORTUGAL).date()
    ]
    unique_events_today = sorted({r["event_id"] for r in activity_rows})
    daily_per_strategy = {
        name: {
            "entries": sum(r["strategy"] == name for r in activity_rows),
            "minimum_target": MIN_DAILY_ENTRIES_TARGET_PER_ACCOUNT,
            "maximum": MAX_DAILY_ENTRIES_PER_ACCOUNT,
            "target_met": sum(r["strategy"] == name for r in activity_rows) >= MIN_DAILY_ENTRIES_TARGET_PER_ACCOUNT,
            "remaining_to_minimum": max(0, MIN_DAILY_ENTRIES_TARGET_PER_ACCOUNT - sum(r["strategy"] == name for r in activity_rows)),
        }
        for name in STRATEGIES
    }
    if market_research["experimental_account"]["created"]:
        from .research_pipeline import read_journal
        experimental_today=[r for r in read_journal(root) if r["kind"]=="FORECAST" and r["stake_eur"]>0 and parse_iso(r["forecast_utc"]).astimezone(PORTUGAL).date()==now.astimezone(PORTUGAL).date()]
        daily_per_strategy["EXPERIMENTAL_MULTI_MARKET"]={"entries":len(experimental_today),"minimum_target":MIN_DAILY_ENTRIES,"maximum":MAX_DAILY_ENTRIES,"target_met":len(experimental_today)>=MIN_DAILY_ENTRIES,"remaining_to_minimum":max(0,MIN_DAILY_ENTRIES-len(experimental_today))}
    else:experimental_today=[]
    daily_activity = {
        "per_strategy": daily_per_strategy,
        "strategies_below_minimum": [
            name for name, stats in daily_per_strategy.items() if not stats["target_met"]
        ],
        "local_date": now.astimezone(PORTUGAL).date().isoformat(),
        "min_distinct_events_target": 5,
        "preferred_max_distinct_events": 10,
        "distinct_events_recorded": len(unique_events_today),
        "paper_entries_across_all_accounts": len(activity_rows)+len(experimental_today),
        "reference_entries": sum(r["strategy"] == "MARKET_DAILY_REFERENCE" for r in activity_rows),
        "unique_event_ids": unique_events_today,
        "minimum_met": all(s["target_met"] for s in daily_per_strategy.values()),
        "caveat": "User-requested daily PAPER research fills to five with EUR 0.50 positions, without claiming validated edge; prices, future kickoff and risk caps remain mandatory."
    }
    global_file=root/"reports/global_discovery_latest.json"
    global_snapshot=json.loads(global_file.read_text()) if global_file.exists() else None
    from .validation_progress import validation_progress
    from .selection_audit import audit_selections,verify_official_results
    official_verification=verify_official_results(root,now,fetcher=fetcher)
    admission_report=admission.report()
    learning_report=learning.report((*STRATEGIES,'EXPERIMENTAL_MULTI_MARKET'))
    # Forecasts use their actual registration clocks, after analysis began. The
    # published snapshot must include them; otherwise the balance UI correctly
    # rejects the snapshot as containing records newer than its as-of timestamp.
    finished=clock()
    if finished.tzinfo is None:raise ValueError('Publication clock must be timezone aware')
    published_at=max(now,finished.astimezone(UTC))
    market_research['asof_utc']=published_at.isoformat()
    atomic_json(root/'reports/market_research_latest.json',market_research)
    report = {
        "selection_experiment":selection_experiment.report(),
        "value_shortlist": selection_experiment.value_shortlist(published_at),
        "selection_audit":dict(audit_selections(root),official_verification=official_verification),
        "player_context":player_context,
        "in_play": in_play.report(in_play_rows, in_play_diagnostics, len(in_play_new)),
        "runtime_status":runtime,
        "pricing_readiness":market_research['pricing_readiness'],
        "validation_progress":validation_progress(admission_report,learning_report,market_research),
        "global_discovery":global_snapshot,
        "asof_utc": published_at.isoformat(),
        "analysis_started_utc": now.isoformat(),
        "experiment": "PARALLEL_INDEPENDENT_PAPER_ACCOUNTS_V3",
        "daily_paper_minimum": daily_minimum,
        "daily_reference": daily_reference,
        "market_price_research": price_report,
        "daily_activity": daily_activity,
        "aggregate_risk": risk.summary(),
        "admission_validation":admission_report,
        "historical_learning": learning_report,
        "market_research": market_research,
        "ledger_audit": audit_ledgers(root, now),
        "market_activity": market_activity(root, events, now),
        "validation_readiness": {"real_money_ready": False, "market_edge_verified": False,
            "nba_nhl_models": "AUTOMATED_PROSPECTIVE_TESTS_WITH_CONDITIONAL_025_PERCENT_PAPER",
            "goal_markets": "AUTOMATED_TIMESTAMPED_QUOTES_FORECASTS_AND_SETTLEMENT",
            "holdout_caveat": "Prequential score walk-forward is not independent market-based holdout."},
        "frequency_strategies": frequency_results,
        "daily_target_policy": "Each account fills to five daily PAPER positions using explicitly unvalidated EUR 0.50 research entries when ordinary validated entries are insufficient. Ordinary value admission, real quote/future-event requirements and exposure caps remain unchanged. Maximum ten per account; no real bets.",
        "registered_strategies": registry,
        "policy": "Existing balances and settled records persist; only brand-new strategies start with EUR 1000.",
        "sports_tested": sorted(matches),
        "strategy_names": list(STRATEGIES),
        "initial_bank_per_strategy_eur": INITIAL_BANKROLL_EUR,
        "historical": historical,
        "accounts": after,
        "provenance": provenance,
        "sources": {"fixtures": coverage["sources_ok"], "failures": coverage["sources_failed"]},
        "events_seen": len(events), "new_paper_entries": entry_counts,
        "entry_diagnostics": {"rejections": rejected, "new_entries": sum(entry_counts.values()), "unit": "strategy-event evaluations"},
        "newly_settled": settle_counts["settled_this_run"],
        "missing_final_event_ids": missing_final_ids,
        "statistic_settlement": stat_settlement,
        "restrictions": [
            "No real bets; outcomes do not imply profit guarantee.",
            "Historical comparison has NO historic book prices; historical ROI deliberately missing.",
            "Model ranking selected on same research data is NOT independently validated.",
            "Unverified external returns not imported.",
            "Money wagered is virtual and book execution/liquidity not confirmed.",
            "Current matchup name mismatches are rejected, not guessed.",
            "No odds: no paper wager.",
            "Market daily reference is NON-VALUE control, not an edge or investment recommendation.",
            "Strategy portfolios are correlated; never sum as independent diversification.",
            "New positions obey aggregate event and total risk limits; legacy entries are never rewritten.",
            "Uncertainty sensitivity is not yet a calibrated statistical interval.",
        ],
    }
    from .decision_review import write_review
    write_review(root, published_at)
    path = root / "reports" / "strategy_lab_latest.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf8")
    archive = root / "reports" / "strategy_lab_runs" / (published_at.date().isoformat() + ".jsonl")
    archive.parent.mkdir(exist_ok=True, parents=True)
    with archive.open("a", encoding="utf8") as sink:
        sink.write(json.dumps({"utc": published_at.isoformat(), "events": len(events),
                               "entries": entry_counts, "settled": settle_counts["settled_this_run"],
                               "sources_ok": coverage["sources_ok"],
                               "historical_counts": {k:v["n"] for k,v in historical.items()}},
                              ensure_ascii=False) + "\n")
    accounts_path = root / "data" / "strategy_accounts_v3.json"
    accounts_path.write_text(json.dumps({"updated_utc": published_at.isoformat(), "accounts": after},
                                        ensure_ascii=False, indent=2) + "\n", encoding="utf8")
    return report


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, default=Path("."))
    options = parser.parse_args()
    data = run_strategy_lab(options.root, dt.datetime.now(UTC))
    print(json.dumps({"time": data["asof_utc"],
                      "matches": data["provenance"]["matches_per_league"],
                      "model_scores": {k: {"n":s["n"], "brier":s["brier"], "log_loss":s["log_loss"]} for k,s in data["historical"].items()},
                      "accounts": {k: {"balance":a["bankroll_eur"], "open":a["open"]} for k,a in data["accounts"].items()},
                      "entries": data["new_paper_entries"]}, ensure_ascii=False))
