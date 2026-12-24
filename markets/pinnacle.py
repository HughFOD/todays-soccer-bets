"""Pinnacle's match-result odds, saved in the background to test the picks against. Never shown and never used in a pick.

Pinnacle takes the sharpest bets, so its prices are a good independent yardstick. Each scheduled run appends one row
per upcoming match to data/pinnacle_history.csv. Matching a pick's `id` in data/track_record.csv to these rows shows
whether Pinnacle agreed with it, and how Pinnacle's price moved between the day it was listed and match day.

One request per competition with upcoming matches costs one credit (about 12 a day). Any problem here is printed and
ignored: it must never stop or slow the daily update.
"""
from __future__ import annotations

import json
import math
import os
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
PATH = ROOT / "data" / "pinnacle_history.csv"
COLS = ["fetched_at", "id", "league", "kickoff", "home", "away", "h", "d", "a"]
MAX_FAILURES = 2     # stop asking after this many failed requests


def rows(events, league: str, now: pd.Timestamp) -> list[dict]:
    """One row per match that hasn't started and has all three prices; anything malformed is skipped."""
    out = []
    for ev in events if isinstance(events, list) else []:
        try:
            if pd.Timestamp(ev["commence_time"]) <= now:
                continue
            bk = next(b for b in ev["bookmakers"] if b["key"] == "pinnacle")
            mk = next(m for m in bk["markets"] if m["key"] == "h2h")
            price = {o["name"]: float(o["price"]) for o in mk["outcomes"]}
            odds = [price[ev["home_team"]], price["Draw"], price[ev["away_team"]]]
            if not all(math.isfinite(x) and x > 1 for x in odds):
                continue
            out.append({"fetched_at": now.isoformat(timespec="minutes"), "id": ev["id"], "league": league,
                        "kickoff": ev["commence_time"], "home": ev["home_team"], "away": ev["away_team"],
                        "h": odds[0], "d": odds[1], "a": odds[2]})
        except (KeyError, TypeError, ValueError, AttributeError, StopIteration):
            continue
    return out


def collect(key: str, raw: dict, remaining, now: pd.Timestamp | None = None, path: Path | None = None):
    """Save today's Pinnacle odds for every competition in `raw` with matches. Returns the credits left.
    Skipped for runs started by hand, like the extra markets."""
    if os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch":
        return remaining
    try:
        from .usbooks import SPORTS, get
        now = now or pd.Timestamp.now(tz="America/New_York")
        path = path or PATH
        found, failures = [], 0
        for sport in SPORTS:
            if not any(events for k, events in raw.items() if k.split("|")[0] == sport):
                continue
            try:
                body, headers = get(f"https://api.the-odds-api.com/v4/sports/{sport}/odds?bookmakers=pinnacle"
                                    f"&markets=h2h&oddsFormat=decimal&apiKey={key}", tries=1, timeout=10)
                remaining = headers.get("x-requests-remaining") or remaining
                found += rows(json.loads(body), SPORTS[sport], now)
            except Exception as e:
                failures += 1
                print(f"  skipped Pinnacle {sport}: {type(e).__name__}")
                if failures >= MAX_FAILURES:
                    break
        if found:
            path.parent.mkdir(parents=True, exist_ok=True)
            pd.DataFrame(found, columns=COLS).to_csv(path, mode="a", header=not path.exists(), index=False)
        print(f"  Pinnacle (saved, not shown): {len(found)} matches")
    except Exception as e:
        print(f"  Pinnacle odds not saved: {type(e).__name__}")
    return remaining
