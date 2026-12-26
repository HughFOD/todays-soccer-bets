"""This week's soccer odds at American sportsbooks and prediction markets, from The Odds API.

Needs an API key saved in odds_api_key.txt in the project folder (or the
ODDS_API_KEY environment variable). One refresh of fifteen competitions uses up to 30
credits for match results and 30 for goals over/under (two regions each): about
1,800 a month of the 20K plan's 20,000, plus the game-day extra markets.

- Sites: FanDuel, DraftKings, Fanatics, BetMGM and Caesars, plus the prediction
  markets Kalshi and Polymarket (largest first). Every other site is ignored.
- Consensus: every site's odds turned into chances with its margin removed (exchange
  prices before their fee), a site far from the others dropped, then averaged with Kalshi
  and Polymarket counting three times (see consensus()).
- Flags: a site whose odds are better than the consensus (by at least 0.1%)
  (and no more than 25%, which is almost always a stale or mistyped price).
"""
from __future__ import annotations

import http.client
import json
import os
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd

from .consensus import _probs
from .fairprice import MAX_EDGE, pool

ROOT = Path(__file__).resolve().parent.parent
SPORTS = {"soccer_epl": "Premier League", "soccer_efl_champ": "Championship", "soccer_spain_la_liga": "La Liga",
          "soccer_germany_bundesliga": "Bundesliga", "soccer_italy_serie_a": "Serie A",
          "soccer_france_ligue_one": "Ligue 1", "soccer_uefa_champs_league": "Champions League",
          "soccer_uefa_europa_league": "Europa League", "soccer_fa_cup": "FA Cup",
          "soccer_germany_dfb_pokal": "DFB-Pokal", "soccer_spain_copa_del_rey": "Copa del Rey",
          "soccer_italy_coppa_italia": "Coppa Italia", "soccer_france_coupe_de_france": "Coupe de France",
          "soccer_england_efl_cup": "Carabao Cup", "soccer_uefa_europa_conference_league": "Conference League"}
# National teams. A competition that's out of season returns no matches, and The Odds API doesn't charge for those.
NATIONAL = {"soccer_uefa_nations_league": "Nations League", "soccer_uefa_euro_qualification": "Euro qualifiers",
            "soccer_fifa_world_cup_qualifiers_europe": "World Cup qualifiers (Europe)",
            "soccer_fifa_world_cup_qualifiers_south_america": "World Cup qualifiers (South America)",
            "soccer_fifa_world_cup": "World Cup", "soccer_uefa_european_championship": "Euros",
            "soccer_conmebol_copa_america": "Copa América", "soccer_africa_cup_of_nations": "Africa Cup of Nations"}
CLUBS = dict(SPORTS)
SPORTS = {**SPORTS, **NATIONAL}
REGIONS = ("us", "us_ex")
SITES = {  # key -> (display name, kind). Only these sites are used, listed by US market share
    # (sportsbooks: Q3 2026 revenue share; prediction markets: trading volume).
    "fanduel": ("FanDuel", "Sportsbook"), "draftkings": ("DraftKings", "Sportsbook"),
    "fanatics": ("Fanatics", "Sportsbook"), "betmgm": ("BetMGM", "Sportsbook"),
    "williamhill_us": ("Caesars", "Sportsbook"),
    "kalshi": ("Kalshi", "Prediction market"), "polymarket": ("Polymarket", "Prediction market"),
}
THRESHOLD = 0.02

# Prediction markets quote prices before their trading fee; sportsbooks build their cut into the odds.
# To compare like with like, Kalshi and Polymarket odds are converted to what a bettor actually gets
# after the fee for buying at the listed price (a "taker" trade). Both charge
#   fee per contract = rate x price x (1 - price)      (price in dollars, contract pays $1)
# Kalshi: rate 0.07 (its general fee schedule). Polymarket US: rate 0.05 for sports (from July 2026).
# Both round the fee up to the next cent per order, which is ignored here (it matters only for tiny orders).
FEE_RATES = {"kalshi": 0.07, "polymarket": 0.05}


def after_fees(site: str, odds: float) -> float:
    """Decimal odds a bettor really gets at `site` once its trading fee is paid."""
    rate = FEE_RATES.get(site)
    if not rate or odds is None or not np.isfinite(odds) or odds <= 1:
        return odds
    p = 1 / odds
    return 1 / (p + rate * p * (1 - p))


TOTALS_REGION = "us,us_ex"   # goals over/under: sportsbooks and prediction markets
TOTALS_MAX_LEAGUES = 2  # used only when limiting goals odds to the busiest leagues
TOTALS_ALL_ABOVE = 2000  # with more credits than this left (a paid plan), fetch goals odds for every league
PINNACLE_CREDITS = 12  # about what Pinnacle's odds cost a day (one credit per competition with matches)
TOTALS_DAYS = 1        # fetch goals over/under for leagues with a match today (New York time); keeps the free plan under 500 a month
ET = "America/New_York"


# How much each site counts in the expected chance (fit to closing prices once a few months of history exist).
# Prediction markets are the better-informed prices: when they
# disagree with the sportsbooks, the sportsbooks move toward them by kick-off, not the other way round (review of
# Dec 2026), so they count three times as much. Every other site counts once.
SITE_WEIGHT = {"kalshi": 3.0, "polymarket": 3.0}
OUTLIER = 0.15   # a site whose chance for any result is this far from the other sites' median is left out


def before_fees(site: str, odds):
    """Undo after_fees: the exchange's own price, used for the expected chance (the fee is the bettor's cost,
    not the market's view). Works on a number or an array."""
    rate = FEE_RATES.get(site)
    a = np.asarray(odds, float)
    if not rate:
        return a
    with np.errstate(invalid="ignore", divide="ignore"):
        p = ((1 + rate) - np.sqrt((1 + rate) ** 2 - 4 * rate / a)) / (2 * rate)
        return np.where((a > 1) & np.isfinite(p) & (p > 0), 1 / p, a)


def consensus(sites, O, min_sites: int = 2):
    """Expected chance of each outcome from several sites' odds (rows = sites, columns = outcomes, after fees).

    Each site's odds become chances with its margin removed (exchange prices before their fee), a site far from
    the others' median is dropped, and the rest are pooled with SITE_WEIGHT. Returns (chances, kept) where kept
    is a boolean mask over the rows, or (None, mask) when fewer than min_sites usable sites remain."""
    sites = list(sites)
    O = np.asarray(O, float)
    F = np.vstack([before_fees(s, O[i]) for i, s in enumerate(sites)]) if len(sites) else O
    P = _probs(F)
    ok = np.isfinite(P).all(1)
    with np.errstate(divide="ignore"):
        over = (1 / F).sum(1)
    ok &= ~(np.array([s in FEE_RATES for s in sites]) & (over > 1.06))   # a thin, broken exchange order book
    if ok.sum() >= 3:
        for i in np.where(ok)[0]:
            others = ok.copy(); others[i] = False
            if np.abs(P[i] - np.median(P[others], axis=0)).max() > OUTLIER:
                ok[i] = False
    if ok.sum() < min_sites:
        return None, ok
    w = np.array([SITE_WEIGHT.get(s, 1.0) for s in sites])[ok]
    C = pool(np.log(P[ok])[:, None, :], w / w.sum(), 1.0)[0]
    return C, ok


def api_key() -> str | None:
    if os.environ.get("ODDS_API_KEY"):
        return os.environ["ODDS_API_KEY"].strip()
    f = ROOT / "odds_api_key.txt"
    return f.read_text().strip() if f.exists() else None


# The Odds API lists Polymarket's US exchange as "polymarket_us" and the international one as "polymarket".
# The site covers the US exchange (its fee is the one in FEE_RATES), so its odds are kept under "polymarket".
ALIASES = {"polymarket_us": "polymarket"}


def same_site(ev: dict) -> dict:
    """Rename aliased sites in one event; where both names quote the match, keep the US exchange's odds."""
    bks = ev.get("bookmakers")
    if not bks or not any(b.get("key") in ALIASES for b in bks):
        return ev
    keep = {ALIASES[b["key"]] for b in bks if b.get("key") in ALIASES}
    ev["bookmakers"] = [{**b, "key": ALIASES[b["key"]]} if b.get("key") in ALIASES else b
                        for b in bks if b.get("key") not in keep]
    return ev


def number(x) -> float | None:
    """x as a finite number, or None."""
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if np.isfinite(v) else None


def clean(ev) -> dict | None:
    """One event from The Odds API without its broken parts, so a bad reply can't stop the update: an outcome
    without a name or a numeric price (or with a line that isn't a number) is dropped, as is a site or market without
    a key. Returns None when the match itself is unusable (no id, teams or kickoff time)."""
    if not isinstance(ev, dict) or not all(isinstance(ev.get(k), str) and ev[k] for k in
                                           ("id", "home_team", "away_team", "commence_time")):
        return None
    try:
        if pd.Timestamp(ev["commence_time"]).tzinfo is None:
            return None
    except ValueError:
        return None
    dicts = lambda xs: [x for x in xs if isinstance(x, dict)] if isinstance(xs, list) else []
    good = lambda o: (isinstance(o.get("name"), str) and number(o.get("price")) is not None
                      and (o.get("point") is None or number(o["point"]) is not None))
    tidy = lambda o: {**o, "price": number(o["price"]),
                      **({"point": number(o["point"])} if isinstance(o.get("point"), str) else {})}
    return {**ev, "bookmakers": [
        {**b, "markets": [{**m, "outcomes": [tidy(o) for o in dicts(m.get("outcomes")) if good(o)]}
                          for m in dicts(b.get("markets")) if isinstance(m.get("key"), str)]}
        for b in dicts(ev.get("bookmakers")) if isinstance(b.get("key"), str)]}


class Outage:
    """Counts requests in a row that got no answer (a timeout, lost connection or server error), so a loop can stop
    instead of waiting about a minute on every one. A refusal such as "out of season" (4xx) is an answer."""

    def __init__(self, limit: int = 3):
        self.limit, self.count = limit, 0

    def ok(self) -> None:
        self.count = 0

    def failed(self, e: Exception) -> bool:
        """Record a failure; True when it's time to stop."""
        answered = isinstance(e, urllib.error.HTTPError) and e.code < 500
        if answered or not isinstance(e, (urllib.error.URLError, http.client.HTTPException, OSError)):
            self.count = 0
        else:
            self.count += 1
        return self.count >= self.limit


def fetch(key: str, sport: str, region: str, markets: str = "h2h") -> tuple[list, str | None]:
    url = (f"https://api.the-odds-api.com/v4/sports/{sport}/odds?regions={region}&markets={markets}"
           f"&oddsFormat=decimal&apiKey={key}")
    body, headers = get(url)
    fetch.last_cost = headers.get("x-requests-last")
    events = json.loads(body)
    events = [clean(ev) for ev in events] if isinstance(events, list) else []
    return [same_site(ev) for ev in events if ev], headers.get("x-requests-remaining")


def get(url: str, tries: int = 3, timeout: int = 20):
    """Download a URL, trying again after a short wait if the connection fails or the server errors (not on 4xx,
    which a retry won't fix). Returns (body bytes, headers)."""
    import time
    for i in range(tries):
        try:
            with urllib.request.urlopen(url, timeout=timeout) as r:
                return r.read(), r.headers
        except urllib.error.HTTPError as e:
            if e.code < 500 or i == tries - 1:
                raise
        except (urllib.error.URLError, TimeoutError, ConnectionError):
            if i == tries - 1:
                raise
        time.sleep(3 * (i + 1))


def download(key: str, dest: Path) -> dict:
    """Save the raw responses (so pages can be rebuilt without spending credits)."""
    out, remaining, first = {}, None, None
    outage = Outage()
    for sport in SPORTS:
        for region in REGIONS:
            try:
                out[f"{sport}|{region}"], remaining = fetch(key, sport, region)
                outage.ok()
                if first is None:   # credits left before the first request = after it + what it cost
                    first = float(remaining) + float(getattr(fetch, "last_cost", None) or 1)
            except Exception as e:  # league out of season, or a temporary error
                print(f"  skipped {sport} {region}: {e}")
                out[f"{sport}|{region}"] = []
                if outage.failed(e):   # keep the last good pages; the back-up run tries again
                    raise SystemExit("The odds service isn't answering, so the pages were left as they were.")
    try:
        paid = float(remaining) > TOTALS_ALL_ABOVE
    except (TypeError, ValueError):
        paid = False
    for sport in (SPORTS if paid else soon_sports(out)):
        try:
            out[f"{sport}|{TOTALS_REGION}|totals"], remaining = fetch(key, sport, TOTALS_REGION, "totals")
            outage.ok()
        except Exception as e:
            print(f"  skipped {sport} totals: {e}")
            if outage.failed(e):
                print("  the odds service isn't answering: going on without the other goals odds")
                break
    from . import extras
    try:
        base_used = float(first) - float(remaining)
    except (TypeError, ValueError):
        base_used = 60.0
    after_base = remaining
    from . import pinnacle
    remaining = pinnacle.collect(key, out, remaining)     # saved for testing the picks; never part of `out`
    ext, remaining, info = extras.download(key, out, remaining, base_per_day=max(base_used + PINNACLE_CREDITS, 30.0))
    log_credits({"date": datetime.now(timezone.utc).strftime("%Y-%m-%d"), "left_after_odds": after_base,
                 "odds_used": round(base_used), **info, "left": remaining})
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text(json.dumps({"fetched": datetime.now(timezone.utc).isoformat(), "remaining": remaining,
                                "data": out, "extras": ext}))
    print(f"  saved {dest.name}; API credits left this month: {remaining}")
    return out


def log_credits(row: dict, path: Path | None = None) -> None:
    """data/credits.csv: one line per morning run, to keep an eye on the monthly allowance."""
    import csv
    path = path or Path(__file__).resolve().parent.parent / "data" / "credits.csv"
    new = not path.exists()
    with path.open("a", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(row))
        if new:
            w.writeheader()
        w.writerow(row)


def soon_sports(raw: dict, now: pd.Timestamp | None = None, days: int = TOTALS_DAYS,
                limit: int = TOTALS_MAX_LEAGUES) -> list[str]:
    """Leagues with a match kicking off between now and the end of the last of `days` days:
    the `limit` leagues with the most such matches."""
    now = now or pd.Timestamp.now(tz=ET)
    end = (now.tz_convert(ET).normalize() + pd.Timedelta(days=days))
    count: dict[str, set] = {}
    for k, events in raw.items():
        if k.endswith("|totals"):
            continue
        sport = k.split("|")[0]
        for ev in events:
            ko = pd.Timestamp(ev["commence_time"]).tz_convert(ET)
            if now < ko < end:
                count.setdefault(sport, set()).add(ev["id"])
    return sorted(count, key=lambda s: -len(count[s]))[:limit]


def totals_table(raw: dict) -> pd.DataFrame:
    """One row per match, site and goals line: decimal odds for over and under."""
    rows = []
    for k, events in raw.items():
        if not k.endswith("|totals"):
            continue
        sport = k.split("|")[0]
        for ev in events:
            for bk in ev.get("bookmakers", []):
                if bk["key"] not in SITES:
                    continue
                mk = next((m for m in bk.get("markets", []) if m.get("key") == "totals"), None)
                if not mk:
                    continue
                by_point = {}
                for o in mk.get("outcomes", []):
                    if o.get("point") is not None and o.get("name") in ("Over", "Under"):
                        by_point.setdefault(float(o["point"]), {})[o["name"]] = after_fees(bk["key"], o["price"])
                for point, pr in by_point.items():
                    if "Over" in pr and "Under" in pr:
                        rows.append({"id": ev["id"], "league": SPORTS.get(sport, sport), "kickoff": ev["commence_time"],
                                     "home": ev["home_team"], "away": ev["away_team"], "site": bk["key"],
                                     "point": point, "over": pr["Over"], "under": pr["Under"]})
    t = pd.DataFrame(rows)
    return t.drop_duplicates(["id", "site", "point"]).reset_index(drop=True) if len(t) else t


def price_totals(t: pd.DataFrame, min_sites: int = 3) -> pd.DataFrame:
    """Goals over/under, priced the same way as match results.

    For each match and goals line quoted by at least `min_sites` sites: every site's over/under odds
    become chances with its cut removed, the chances are pooled (see consensus) into the expected
    chance, and each site's expected return is expected chance x decimal odds - 1.
    One row per match, line, side and site.
    """
    out = []
    if t is None or not len(t):
        return pd.DataFrame(out)
    for (mid, point), g in t.groupby(["id", "point"], sort=False):
        O = g[["over", "under"]].to_numpy(float)
        C, ok = consensus(g["site"], O, min_sites)
        if C is None:
            continue
        g, O = g[ok], O[ok]
        r0 = g.iloc[0]
        for k, side in enumerate(("Over", "Under")):
            E = C[k] * O[:, k] - 1
            best = O[:, k].max()
            for i in range(len(g)):
                out.append({"id": mid, "league": r0["league"], "kickoff": r0["kickoff"], "home": r0["home"],
                            "away": r0["away"], "point": point, "side": side, "site": g["site"].iloc[i],
                            "odds": O[i, k], "chance": C[k], "edge": E[i], "best": bool(np.isclose(O[i, k], best))})
    return pd.DataFrame(out)


def to_table(raw: dict) -> pd.DataFrame:
    """One row per match and site: decimal odds for home, draw and away. Only the sites in SITES."""
    rows = []
    for k, events in raw.items():
        sport = k.split("|")[0]
        for ev in events:
            for bk in ev.get("bookmakers", []):
                if bk["key"] not in SITES:
                    continue
                h2h = next((mk for mk in bk.get("markets", []) if mk.get("key") == "h2h"), None)
                if not h2h:
                    continue
                price = {o["name"]: after_fees(bk["key"], o["price"]) for o in h2h.get("outcomes", [])}
                oh, od, oa = price.get(ev["home_team"]), price.get("Draw"), price.get(ev["away_team"])
                if None in (oh, od, oa):
                    continue
                rows.append({"id": ev["id"], "league": SPORTS.get(sport, sport), "kickoff": ev["commence_time"],
                             "home": ev["home_team"], "away": ev["away_team"], "site": bk["key"], "h": oh, "d": od, "a": oa})
    t = pd.DataFrame(rows)
    return t.drop_duplicates(["id", "site"]).reset_index(drop=True) if len(t) else t


def american(dec: float) -> str:
    if dec is None or not np.isfinite(dec) or dec <= 1:
        return ""
    return f"+{100 * (dec - 1):.0f}" if dec >= 2 else f"{-100 / (dec - 1):.0f}"


def price(t: pd.DataFrame, threshold: float = THRESHOLD, min_sites: int = 3) -> tuple[pd.DataFrame, pd.DataFrame]:
    """Returns (matches, quotes).

    matches: one row per match with the consensus chance and odds for each result,
      the best price and site, and any flags.
    quotes: one row per match, site and result, with the site's odds and its edge
      over the consensus (positive = better than the consensus).
    """
    matches, quotes = [], []
    for mid, g in t.groupby("id", sort=False):
        O = g[["h", "d", "a"]].to_numpy(float)
        C, ok = consensus(g["site"], O, min_sites)
        if C is None:
            continue
        g, O = g[ok], O[ok]
        r0 = g.iloc[0]
        row = {"id": mid, "league": r0["league"], "kickoff": r0["kickoff"], "home": r0["home"], "away": r0["away"],
               "n_sites": len(g), "sites": ",".join(g["site"])}
        flags = []
        for k, (o, lab) in enumerate(zip("hda", ("Home", "Draw", "Away"))):
            E = C[k] * O[:, k] - 1
            j = int(np.argmax(O[:, k]))
            row.update({f"cons_{o}": C[k], f"cons_us_{o}": american(1 / C[k]), f"best_{o}": O[j, k],
                        f"best_us_{o}": american(O[j, k]), f"best_site_{o}": SITES[g["site"].iloc[j]][0], f"edge_{o}": E[j]})
            if threshold < E[j] <= MAX_EDGE:
                flags.append(f"{lab} {american(O[j, k])} at {SITES[g['site'].iloc[j]][0]} ({E[j]:+.1%} vs consensus)")
            for i in range(len(g)):
                quotes.append({"id": mid, "site": g["site"].iloc[i], "result": o, "odds": O[i, k], "edge": E[i],
                               "best": i == j or O[i, k] == O[j, k]})
        row["flag"] = "; ".join(flags)
        matches.append(row)
    M = pd.DataFrame(matches)
    if len(M):
        M = M.sort_values("kickoff").reset_index(drop=True)
    return M, pd.DataFrame(quotes)


def scoreboard(quotes: pd.DataFrame, t: pd.DataFrame) -> pd.DataFrame:
    """Which site has the best prices this week."""
    if quotes.empty:
        return pd.DataFrame()
    with np.errstate(divide="ignore"):
        margins = t.assign(margin=(1 / t[["h", "d", "a"]]).sum(1) - 1).groupby("site")["margin"].median()
    q = quotes.groupby("site").agg(matches=("id", "nunique"), avg_edge=("edge", "mean"), best_share=("best", "mean"),
                                   flagged=("edge", lambda e: int(((e > THRESHOLD) & (e <= MAX_EDGE)).sum())))
    q["margin"] = margins.reindex(q.index)
    lg = t.groupby("site")["league"].agg(lambda s: s.iloc[0] if s.nunique() == 1 else "")
    q["only"] = lg.reindex(q.index).fillna("")
    q["name"] = [SITES[s][0] for s in q.index]
    q["kind"] = [SITES[s][1] for s in q.index]
    order = {k: i for i, k in enumerate(SITES)}  # market-share order
    return q.sort_index(key=lambda ix: ix.map(order)).reset_index()
