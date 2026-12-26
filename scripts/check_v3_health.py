"""Read-only V3 health audit; never mutate or settle ledger records."""
from __future__ import annotations
import datetime as dt
import json
import os
from pathlib import Path


def check(root: Path, now: dt.datetime) -> tuple[bool, list[str], list[str]]:
    errors, warnings = [], []
    try:
        report=json.loads((root/"reports/strategy_lab_latest.json").read_text(encoding="utf8"))
        accounts=json.loads((root/"data/strategy_accounts_v3.json").read_text(encoding="utf8"))
        latest=dt.datetime.fromisoformat(report["asof_utc"])
        age=(now-latest).total_seconds()/3600
        if age > 4:
            errors.append(f"Strategy lab last report is {age:.1f} hours old (limit 4h)")
        if age < -0.2:
            errors.append("Lab report timestamp is in the future")
        if accounts["accounts"] != report["accounts"]:
            errors.append("Account summary does not match last strategy lab")
        if len(accounts["accounts"]) != 12:
            errors.append("Not all 12 V3 paper wallets are present")
        audit=report.get("ledger_audit") or {}
        if not audit:
            warnings.append("New ledger audit metrics not yet published")
        if audit.get("overdue_count",0):
            warnings.append(f"{audit['overdue_count']} positions pending beyond 5h after kickoff; investigate official final")
        risk=report.get("aggregate_risk") or {}
        if not risk:
            warnings.append("New aggregate paper risk metrics not yet published")
        if report.get("missing_final_event_ids"):
            warnings.append(f"{len(report['missing_final_event_ids'])} started events awaiting official result")
        research = report.get("market_research")
        if research:
            research_path = root/"reports/market_research_latest.json"
            if not research_path.exists():
                errors.append("Multi-market report was not persisted")
            else:
                published = json.loads(research_path.read_text())
                if published != research:
                    errors.append("Multi-market report and lab summary differ")
            if research.get("history",{}).get("games_per_sport") and not (root/"data/score_history_v3.json").exists():
                errors.append("Historical score cache was not persisted")
            if research.get("team_statistics_history",{}).get("events_with_statistics",0) and not (root/"data/football_statistics_v3.json").exists():
                errors.append("Football statistics cache was not persisted")
            journal = root/"data/market_research_v3.jsonl"
            rows = [json.loads(line) for line in journal.read_text().splitlines() if line.strip()] if journal.exists() else []
            forecasts = {r["id"]:r for r in rows if r["kind"]=="FORECAST"}
            settlements = {r["forecast_id"]:r for r in rows if r["kind"]=="SETTLEMENT"}
            if len({r["id"] for r in rows}) != len(rows):
                errors.append("Duplicate multi-market journal IDs")
            if any(fid not in forecasts for fid in settlements):
                errors.append("Settlement references an unknown forecast")
            if len(forecasts) != research["forecasts_total"]:
                errors.append("Multi-market journal forecast count mismatch")
            trades = [r for r in forecasts.values() if r["stake_eur"]>0]
            expected = 1000+sum(settlements[r["id"]]["pnl_eur"] for r in trades if r["id"] in settlements)
            account = research["experimental_account"]
            if trades and abs(expected-account["bankroll_eur"])>.001:
                errors.append("Experimental virtual bankroll does not reconcile")
            overdue = sum(r["id"] not in settlements and
                          (now-dt.datetime.fromisoformat(r["start_utc"])).total_seconds()>5*3600
                          for r in forecasts.values())
            if overdue:
                warnings.append(f"{overdue} multi-market forecasts await official results after 5h")
    except (ValueError,KeyError,OSError,TypeError) as exc:
        errors.append("Health check cannot read published lab: "+type(exc).__name__)
    try:
        global_path=root/"reports/global_discovery_latest.json"
        if not global_path.exists():
            errors.append("Global discovery report was not persisted")
        else:
            discovery=json.loads(global_path.read_text())
            latest=dt.datetime.fromisoformat(discovery["asof_utc"])
            if not -0.2<=(now-latest).total_seconds()/3600<=4:
                errors.append("Global discovery report is stale or has a future timestamp")
            calendar=json.loads((root/"data/global_events_v3.json").read_text())
            if calendar["asof_utc"]!=discovery["asof_utc"]:
                errors.append("Global calendar and report timestamps differ")
            if not (root/"data/global_discovery_cache_v3.json").exists():
                errors.append("Global discovery cache was not persisted")
            if not any(q.get("status") not in ("ERROR","UNAVAILABLE")
                       for s in discovery.get("sources",[]) for q in s.get("queries",[])):
                errors.append("No global calendar provider returned a usable response")
            for source in discovery.get("sources",[]):
                if source.get("status") in ("UNAVAILABLE","MISSING_KEY"):
                    warnings.append(source["provider"]+" global discovery unavailable: "+source["status"])
    except (ValueError,KeyError,OSError,TypeError) as exc:
        errors.append("Health check cannot read global discovery: "+type(exc).__name__)
    return not errors,errors,warnings


def audit_published(root, now, lab_conclusion='', recovery_outcome='success'):
    from sports_intelligence.runtime_freshness import freshness

    status = freshness(root, now)
    _, errors, warnings = check(root, now)
    if lab_conclusion and lab_conclusion != 'success':
        errors.append('Upstream strategy lab did not succeed: ' + lab_conclusion)
    if recovery_outcome != 'success':
        errors.append('Recovery step did not complete successfully')
    for name, info in status['components'].items():
        if info['status'] != 'FRESH':
            errors.append(f"{name}: {info['status']} (age {info['age_minutes']} min, "
                          f"limit {status['maximum_age_minutes']} min)")
    return status, errors, warnings


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument('--published', action='store_true')
    root = Path(__file__).resolve().parents[1]
    now = dt.datetime.now(dt.timezone.utc)
    details = []
    if parser.parse_args().published:
        status, errors, warnings = audit_published(
            root, now, os.getenv('LAB_CONCLUSION', ''), os.getenv('RECOVERY_OUTCOME', 'success'))
        print(json.dumps(status, allow_nan=False))
        for name, info in status['components'].items():
            details.append(f"{name}: {info['status']} (age {info['age_minutes']} min)")
    else:
        _, errors, warnings = check(root, now)
    state = 'FAILED' if errors else 'DEGRADED' if warnings else 'OPERATIONAL'
    print('PAPER audit: ' + state)
    for item in warnings:
        print("::warning::" + item)
    for item in errors:
        print("::error::" + item)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf8") as fp:
            fp.write("## V3 paper health check\n\n")
            fp.write("Status: **" + state + "**\n\n")
            for line in details + warnings + errors:
                fp.write("- " + line + "\n")
    raise SystemExit(1 if errors else 0)
