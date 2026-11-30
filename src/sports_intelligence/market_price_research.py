"""Prospective market-price experiment with fixed hypothetical units."""
import datetime as dt
import json
from collections import Counter
from pathlib import Path

from .daily_reference import local_day, quote_for_reference
from .feeds import SCOREBOARDS
from .scanner import parse_iso

JOURNAL = Path("data/market_price_research_v3.jsonl")
VERSION = "MARKET_PRICE_ALL_OUTCOMES-1.0"
DAILY_CAP = 10


def pending(records):
    return {(row["sport"], parse_iso(row["start_utc"]).date()) for row in records
            if row["status"] == "OPEN"}


def run(root, events, finals, now, records, *, can_open):
    from .strategy_lab import save_jsonl

    changed = False
    for row in records:
        if row["status"] != "OPEN" or parse_iso(row["start_utc"]) > now:
            continue
        result = finals.get(row["event_id"])
        if not result or result.get("outcome") not in (0, 1, 2):
            continue
        outcome = result["outcome"]
        if row["market"] == "ML":
            if outcome == 1:
                if row["sport"] == "nfl":
                    row.update(status="VOID", unit_pnl=0.0, settlement_utc=now.isoformat())
                    changed = True
                continue
            outcome = int(outcome == 2)
        won = outcome == row["selection_index"]
        pnl = row["odds"][outcome] - 1 if won else -1
        row.update(status="SETTLED", unit_pnl=round(pnl, 6), settlement_utc=now.isoformat())
        changed = True

    universe = root / "data/global_events_v3.json"
    if universe.exists():
        snapshot = json.loads(universe.read_text(encoding="utf8"))
        if dt.timedelta(0) <= now - parse_iso(snapshot["asof_utc"]) <= dt.timedelta(hours=8):
            merged = {event["id"]: event for event in snapshot["events"]}
            merged.update((event["id"], event) for event in events)
            events = merged.values()

    seen = {row["event_id"] for row in records}
    today = sum(local_day(parse_iso(row["forecast_utc"])) == local_day(now) for row in records)
    coverage = {}
    candidates = []
    new_entries = 0
    for event in events:
        if event.get("status") != "pre":
            continue
        sport = event["sport"]
        if not now < parse_iso(event["start_utc"]) <= now + dt.timedelta(hours=48):
            continue
        stats = coverage.setdefault(sport, Counter())
        stats["discovered"] += 1
        route = SCOREBOARDS.get(sport)
        if not route or event.get("paper_execution_enabled") is False:
            stats["unsupported_settlement"] += 1
            continue
        details = quote_for_reference(event, now, outcomes=3 if route.startswith("soccer/") else 2)
        if not details:
            stats["missing_eligible_quote"] += 1
            continue
        start, odds, probabilities, timestamps, bookmakers, quote = details
        ev = [p * price - 1 for p, price in zip(probabilities, odds)]
        pick = max(range(len(ev)), key=ev.__getitem__)
        if ev[pick] < 0:
            stats["negative_expected_return"] += 1
            continue
        stats["positive_or_break_even"] += 1
        candidates.append((-ev[pick], start, event["id"], {
            "strategy": VERSION, "event_id": event["id"], "sport": sport,
            "start_utc": event["start_utc"], "forecast_utc": now.isoformat(),
            "market": quote["market"], "selection_index": pick, "odds": odds,
            "market_no_vig": probabilities, "expected_return": ev[pick],
            "bookmakers": bookmakers, "book_quote_updates_utc": timestamps,
            "source": quote["provider"], "status": "OPEN",
        }))

    if can_open:
        for _, _, event_id, row in sorted(candidates, key=lambda item: item[:3]):
            if today >= DAILY_CAP:
                break
            if event_id in seen:
                continue
            records.append(row)
            seen.add(event_id)
            today += 1
            new_entries += 1
            changed = True
    if changed:
        save_jsonl(root / JOURNAL, records)

    settled = [row for row in records if row["status"] == "SETTLED"]
    return {
        "version": VERSION, "mode": "ZERO_STAKE_UNIT_REPLAY",
        "local_date": local_day(now), "new_entries": new_entries,
        "opened_today": today, "coverage_target": 5, "daily_cap": DAILY_CAP,
        "scanner_fresh": can_open, "coverage_by_competition": coverage,
        "settled": len(settled), "hypothetical_unit_pnl": round(sum(r["unit_pnl"] for r in settled), 6),
    }
