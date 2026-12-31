"""Track record: how the homepage's bets actually turned out.

Every morning (markets.weekly):
  1. record  - every bet the homepage lists is saved to data/track_record.csv, once, at the price
               and site first shown.
  2. update  - while the match is still to come, each saved bet is re-checked against the latest
               expected chance: would the price first shown still beat what's expected now? The last
               check before kickoff is the fairest test of whether a bet was really good value,
               because by then more news is in.
  3. grade   - after the match, the final score from The Odds API decides results, goals totals,
               handicaps, both-teams-to-score and draw-no-bet bets. Corners, cards and player bets
               need match statistics the scores don't include: corners and cards in the six leagues are settled
               from football-data.co.uk results files (grade_stats); player bets are marked "not graded".

Profit assumes $100 on every bet at the price first shown.
"""
from __future__ import annotations

import html
import re
import json
import urllib.request

import numpy as np
import pandas as pd

from .usbooks import ROOT, SPORTS, american

LEDGER = ROOT / "data" / "track_record.csv"
COLS = ["key", "flagged_at", "kickoff", "league", "id", "home", "away", "match", "bet", "kind", "outcome", "point",
        "sites", "n_sites", "odds", "chance", "edge", "last_checked", "last_chance", "last_value", "result", "profit"]
GRADABLE = {"result", "totals", "alternate_totals", "alternate_spreads", "btts", "draw_no_bet", "alternate_team_totals"}
SETTLE_HOURS = 2.5   # a match is treated as finished this long after kickoff
MAX_ROWS = 500       # settled bets listed on the homepage (newest first)
GIVE_UP_DAYS = 3     # the scores endpoint only looks back 3 days

# Corners and cards are settled from football-data.co.uk results files, which record each game's corners
# and yellow and red cards for these leagues. The files are updated a few times a week, so these bets wait
# up to STATS_DAYS for their game to appear.
STATS_KINDS = {"alternate_totals_corners", "alternate_team_totals_corners", "alternate_spreads_corners",
               "corners_1x2", "alternate_totals_cards", "alternate_spreads_cards"}
STATS_LEAGUES = {"Premier League": "E0", "Championship": "E1", "La Liga": "SP1", "Bundesliga": "D1",
                 "Serie A": "I1", "Ligue 1": "F1"}
STATS_DAYS = 10


def settleable(kind: str, league: str) -> bool:
    """Can this bet's result be checked? Score-based bets anywhere; corners and cards only in the six leagues
    with free match statistics. Player bets and the rest can't be, so the site doesn't list them."""
    return kind in GRADABLE or (kind in STATS_KINDS and league in STATS_LEAGUES)


def load() -> pd.DataFrame:
    if LEDGER.exists():
        L = pd.read_csv(LEDGER, dtype={"result": str, "outcome": str, "key": str, "id": str})
        L["result"] = L["result"].fillna("")
        return L
    return pd.DataFrame(columns=COLS)


def save(L: pd.DataFrame) -> None:
    LEDGER.parent.mkdir(parents=True, exist_ok=True)
    L[COLS].to_csv(LEDGER, index=False)


def _get(url):
    from .usbooks import get
    return get(url)


def bet_key(b: dict) -> str:
    point = "" if b.get("point") is None or pd.isna(b.get("point")) else f"{float(b['point']):g}"
    key = f"{b['id']}|{b['kind']}|{b['outcome']}|{point}"
    if "team_totals" in str(b.get("kind")) and b.get("who"):   # both teams can have the same line
        key += f"|{b['who']}"
    return key


def record(L: pd.DataFrame, days: list, now: pd.Timestamp) -> pd.DataFrame:
    """Add every listed bet not already in the ledger."""
    have = set(L["key"]) if len(L) else set()
    new = []
    for _, bets in days:
        for b in bets:
            k = bet_key(b)
            if k in have:
                continue
            have.add(k)
            home, away = b["match"].split(" v ", 1)
            new.append({"key": k, "flagged_at": now.isoformat(), "kickoff": pd.Timestamp(b["ko"]).isoformat(),
                        "league": b["league"], "id": b["id"], "home": home, "away": away, "match": b["match"],
                        "bet": b["bet"], "kind": b["kind"], "outcome": b["outcome"], "point": b.get("point"),
                        "sites": ", ".join(b["sites"]), "n_sites": b.get("n_sites"), "odds": b["dec"],
                        "chance": b["chance"], "edge": b["edge"], "last_checked": now.isoformat(),
                        "last_chance": b["chance"], "last_value": b["edge"], "result": "", "profit": np.nan})
    if not new:
        return L
    N = pd.DataFrame(new, columns=COLS)
    return N if not len(L) else pd.concat([L, N], ignore_index=True)


def update(L: pd.DataFrame, everything: list, now: pd.Timestamp) -> pd.DataFrame:
    """Re-check bets whose match hasn't started against the latest expected chance."""
    if not len(L):
        return L
    latest = {bet_key(b): b["chance"] for b in everything}
    ko = pd.to_datetime(L["kickoff"], utc=True)
    for i in L.index[(ko > now) & (L["result"] == "")]:
        c = latest.get(L.at[i, "key"])
        if c is None or not np.isfinite(c):
            continue
        L.at[i, "last_chance"] = c
        L.at[i, "last_value"] = c * float(L.at[i, "odds"]) - 1
        L.at[i, "last_checked"] = now.isoformat()
    return L



def listed(L: pd.DataFrame, now: pd.Timestamp) -> dict:
    """Bets first listed before today that haven't kicked off: key -> (date listed, decimal odds then)."""
    if not len(L):
        return {}
    ET = "America/New_York"
    today = now.tz_convert(ET).normalize()
    fl = pd.to_datetime(L["flagged_at"], utc=True).dt.tz_convert(ET)
    ko = pd.to_datetime(L["kickoff"], utc=True)
    keep = (fl < today) & (ko > now) & (L["result"] == "")
    return {L.at[i, "key"]: (fl[i], float(L.at[i, "odds"])) for i in L.index[keep]}

# ---- grading -------------------------------------------------------------------------------------

def _line(margin: float) -> int:
    """+1 win, 0 push (stake back), -1 loss, for a margin over the line."""
    return 1 if margin > 0 else 0 if margin == 0 else -1


def _asian(margin_at_zero: float, point: float) -> list[tuple[float, int]]:
    """Lines ending in .25 or .75 are two half-bets on the neighbouring lines; others are one bet."""
    if abs((point * 4) % 2) == 1:
        return [(0.5, _line(margin_at_zero + point - 0.25)), (0.5, _line(margin_at_zero + point + 0.25))]
    return [(1.0, _line(margin_at_zero + point))]


def settle(row, hg: int, ag: int) -> list[tuple[float, int]] | None:
    """[(share of stake, +1 win / 0 push / -1 loss), ...], or None if the score can't settle it."""
    kind, out = row["kind"], str(row["outcome"])
    point = float(row["point"]) if pd.notna(row["point"]) else 0.0
    if kind == "result":
        actual = "h" if hg > ag else "a" if ag > hg else "d"
        return [(1.0, 1 if out == actual else -1)]
    if kind in ("totals", "alternate_totals"):
        total = hg + ag
        if out == "Over":
            return _asian(total, -point)
        if out == "Under":
            return _asian(-total, point)
        return None
    if kind == "alternate_spreads":
        if out == row["home"]:
            return _asian(hg - ag, point)
        if out == row["away"]:
            return _asian(ag - hg, point)
        return None
    if kind == "alternate_team_totals":                   # the bet's name starts with the team it's about
        bet = str(row["bet"])
        goals = hg if bet.startswith(str(row["home"])) else ag if bet.startswith(str(row["away"])) else None
        if goals is None:
            return None
        if out == "Over":
            return _asian(goals, -point)
        if out == "Under":
            return _asian(-goals, point)
        return None
    if kind == "btts":
        return [(1.0, 1 if (out == "Yes") == (hg > 0 and ag > 0) else -1)]
    if kind == "draw_no_bet":
        if hg == ag:
            return [(1.0, 0)]
        winner = row["home"] if hg > ag else row["away"]
        return [(1.0, 1 if out == winner else -1)]
    return None


def settle_stats(row, st: dict) -> list[tuple[float, int]] | None:
    """Corner and card bets from one game's statistics: st has hc, ac (corners) and hcards, acards."""
    kind, out = row["kind"], str(row["outcome"])
    point = float(row["point"]) if pd.notna(row["point"]) else 0.0
    what = "corners" if "corners" in kind else "cards"
    h, a = st["h" + ("c" if what == "corners" else "cards")], st["a" + ("c" if what == "corners" else "cards")]
    if kind in ("alternate_totals_corners", "alternate_totals_cards"):
        total = h + a
    elif kind == "alternate_team_totals_corners":         # the bet's name starts with the team it's about
        bet = str(row["bet"])
        total = h if bet.startswith(str(row["home"])) else a if bet.startswith(str(row["away"])) else None
        if total is None:
            return None
    elif kind in ("alternate_spreads_corners", "alternate_spreads_cards"):
        if out == row["home"]:
            return _asian(h - a, point)
        if out == row["away"]:
            return _asian(a - h, point)
        return None
    elif kind == "corners_1x2":
        actual = row["home"] if h > a else row["away"] if a > h else "Draw"
        return [(1.0, 1 if out == actual else -1)]
    else:
        return None
    if out == "Over":
        return _asian(total, -point)
    if out == "Under":
        return _asian(-total, point)
    return None


def _norm(name: str) -> str:
    """Team name in a form both sources share: lower case, no accents, common short forms spelled out."""
    import unicodedata
    s = unicodedata.normalize("NFKD", str(name)).encode("ascii", "ignore").decode().lower()
    for a, b in (("man united", "manchester united"), ("man city", "manchester city"), ("nott'm", "nottingham"),
                 ("wolves", "wolverhampton"), ("sheffield weds", "sheffield wednesday"), ("qpr", "queens park rangers"),
                 ("west brom", "west bromwich"), ("ath madrid", "atletico madrid"), ("ath bilbao", "athletic bilbao"),
                 ("espanol", "espanyol"), ("sociedad", "real sociedad"), ("betis", "real betis"),
                 ("m'gladbach", "monchengladbach"), ("ein frankfurt", "eintracht frankfurt"), ("fc koln", "koln"),
                 ("paris sg", "paris saint germain"), ("st etienne", "saint etienne"), ("inter", "inter milan"),
                 ("leverkusen", "bayer leverkusen"), ("fortuna dusseldorf", "dusseldorf"), ("vallecano", "rayo vallecano")):
        if s == a or s.startswith(a + " "):
            s = b + s[len(a):]
    for w in (" fc", "fc ", " afc", "afc ", " cf", " sc", "1. ", " 1907", " 1846", " 04", " 05", " bc", "ac ", "as ", "ss ",
              "ogc ", "rc ", "stade ", "real club de ", "rcd ", "vfb ", "vfl ", "tsg ", "sv ", "fsv ", "&"):
        s = s.replace(w, " ")
    return " ".join(s.replace("-", " ").replace(".", " ").split())


def _similar(a: str, b: str) -> float:
    import difflib
    a, b = _norm(a), _norm(b)
    if a == b:
        return 1.0
    if a in b or b in a:                  # "leverkusen" in "bayer leverkusen": a match, but an exact one wins
        return 0.9
    return difflib.SequenceMatcher(None, a, b).ratio()


def fetch_stats(needed: set[tuple[str, str]]) -> dict:
    """{(league code, season code): DataFrame of that season's games} from football-data.co.uk."""
    import io
    out = {}
    for lg, season in sorted(needed):
        url = f"https://www.football-data.co.uk/mmz4281/{season}/{lg}.csv"
        try:
            out[(lg, season)] = pd.read_csv(io.BytesIO(_get(url)[0]), encoding="latin-1")
        except Exception as e:
            print(f"  no stats file {lg} {season}: {e}")
    return out


def _season(ko: pd.Timestamp) -> str:
    y = ko.year if ko.month >= 7 else ko.year - 1
    return f"{y % 100:02d}{(y + 1) % 100:02d}"


def find_game(files: dict, row) -> dict | None:
    """The game's corners and cards, matched by league, date (UK time) and the closest team names."""
    lg = STATS_LEAGUES.get(row["league"])
    ko = pd.Timestamp(row["kickoff"]).tz_convert("Europe/London")
    d = files.get((lg, _season(ko)))
    if d is None or not len(d):
        return None
    dates = pd.to_datetime(d["Date"], dayfirst=True, errors="coerce").dt.date
    day = d[dates == ko.date()]
    best, score = None, 0.0
    for _, g in day.iterrows():
        s = min(_similar(row["home"], g["HomeTeam"]), _similar(row["away"], g["AwayTeam"]))
        if s > score:
            best, score = g, s
    if best is None or score < 0.6:
        return None
    try:
        n = lambda c: int(best[c])
        return {"hc": n("HC"), "ac": n("AC"), "hcards": n("HY") + n("HR"), "acards": n("AY") + n("AR")}
    except (KeyError, ValueError):
        return None


def grade_stats(L: pd.DataFrame, now: pd.Timestamp, files: dict | None = None) -> pd.DataFrame:
    """Settle corner and card bets in the six leagues once their games are in the results files."""
    if not len(L):
        return L
    ko = pd.to_datetime(L["kickoff"], utc=True)
    todo = (L["kind"].isin(STATS_KINDS) & L["league"].isin(STATS_LEAGUES) & L["result"].isin(["", "not graded"])
            & (ko < now - pd.Timedelta(hours=SETTLE_HOURS)))
    if not todo.any():
        return L
    if files is None:
        files = fetch_stats({(STATS_LEAGUES[L.at[i, "league"]], _season(ko[i].tz_convert("Europe/London")))
                             for i in L.index[todo]})
    for i in L.index[todo]:
        st = find_game(files, L.loc[i])
        parts = settle_stats(L.loc[i], st) if st else None
        if parts:
            L.at[i, "profit"], L.at[i, "result"] = profit_and_label(parts, float(L.at[i, "odds"]))
        elif st or ko[i] < now - pd.Timedelta(days=STATS_DAYS):
            L.at[i, "result"] = "not graded" if st else "no stats found"
        else:
            L.at[i, "result"] = ""                                        # wait for the file to catch up
    return L


def profit_and_label(parts: list[tuple[float, int]], odds: float, stake: float = 100.0) -> tuple[float, str]:
    profit = sum(stake * sh * ((odds - 1) if o == 1 else 0 if o == 0 else -1) for sh, o in parts)
    outs = {o for _, o in parts}
    label = ("won" if outs == {1} else "lost" if outs == {-1} else "push" if outs == {0}
             else "half won" if profit > 0 else "half lost")
    return round(profit, 2), label


def sports_needed(L: pd.DataFrame, now: pd.Timestamp) -> list[str]:
    if not len(L):
        return []
    ko = pd.to_datetime(L["kickoff"], utc=True)
    due = L[(L["result"] == "") & L["kind"].isin(GRADABLE) & (ko < now - pd.Timedelta(hours=SETTLE_HOURS))]
    names = {v: k for k, v in SPORTS.items()}
    return sorted({names[x] for x in due["league"] if x in names})


def fetch_scores(api_key: str, sports: list[str]) -> dict:
    """{event id: (home goals, away goals)} for completed matches in the last 3 days (2 credits per league)."""
    from .usbooks import Outage
    out, outage = {}, Outage()
    for sp in sports:
        url = f"https://api.the-odds-api.com/v4/sports/{sp}/scores/?daysFrom=3&apiKey={api_key}"
        try:
            events = json.loads(_get(url)[0])
            outage.ok()
        except Exception as e:  # a failed league is retried tomorrow
            print(f"  scores for {sp} not available: {e}")
            if outage.failed(e):
                break
            continue
        for ev in events:
            if not ev.get("completed") or not ev.get("scores"):
                continue
            s = {x["name"]: x["score"] for x in ev["scores"]}
            try:
                out[ev["id"]] = (int(s[ev["home_team"]]), int(s[ev["away_team"]]))
            except (KeyError, TypeError, ValueError):
                continue
    return out


def grade(L: pd.DataFrame, scores: dict, now: pd.Timestamp) -> pd.DataFrame:
    if not len(L):
        return L
    ko = pd.to_datetime(L["kickoff"], utc=True)
    done = ko < now - pd.Timedelta(hours=SETTLE_HOURS)
    for i in L.index[done & (L["result"] == "")]:
        row = L.loc[i]
        if row["kind"] in STATS_KINDS and row["league"] in STATS_LEAGUES:
            continue                                                      # settled by grade_stats
        if row["kind"] not in GRADABLE:
            L.at[i, "result"] = "not graded"
            continue
        if row["id"] in scores:
            parts = settle(row, *scores[row["id"]])
            if parts is None:
                L.at[i, "result"] = "not graded"
                continue
            L.at[i, "profit"], L.at[i, "result"] = profit_and_label(parts, float(row["odds"]))
        elif ko[i] < now - pd.Timedelta(days=GIVE_UP_DAYS):
            L.at[i, "result"] = "no score found"
    return L


# ---- page section ------------------------------------------------------------------------------------

def _usd(x: float) -> str:
    x = round(float(x))
    return f"{'+' if x >= 0 else '−'}${abs(x):,.0f}"


def html_section(L: pd.DataFrame, full: bool = False) -> str:
    """Homepage: the summary and a link. full=True (the Results page): also every settled bet, filterable."""
    e = html.escape
    if not len(L):
        return ""
    start = pd.to_datetime(L["flagged_at"], utc=True).min().tz_convert("America/New_York")
    g = L[L["result"].isin(["won", "lost", "push", "half won", "half lost"])].copy()
    checked = L[pd.to_datetime(L["last_checked"], utc=True) > pd.to_datetime(L["flagged_at"], utc=True)]
    still = f"{100 * (checked['last_value'] > 0).mean():.0f}%" if len(checked) else "–"
    intro = (f"Every bet listed on this page since {start:%B %-d, %Y}, is saved at the price first shown. "
             "Later daily updates before kickoff check it again against the latest odds, and after the match it's settled "
             "from the final score. Profit assumes $100 on each bet.")
    if not len(g):
        return (f"<section class=section style=padding-top:0><div class=wrap><h2>How the picks have done.</h2><p class=sub>{intro}</p>"
                f"<p class=sub><b>{len(L)} bets recorded so far.</b> Results appear here once their matches finish."
                + (f" So far, <b>{still}</b> of the bets re-checked before kickoff were still good value." if len(checked) else "")
                + "</p></div></section>")
    n, profit = len(g), g["profit"].sum()
    w, lo = g["result"].isin(["won", "half won"]).sum(), g["result"].isin(["lost", "half lost"]).sum()
    pu = (g["result"] == "push").sum()
    pbar = float((1 / g["odds"].astype(float)).mean())
    exp_won, exp_profit = float(g["chance"].astype(float).sum()), float(100 * g["edge"].astype(float).sum())
    tiles_full = (f"<div class='stats lw'><div class=stat><div class=v>{w} of {n}</div>"
                  f"<div class=l>won{f', {pu} push' if pu else ''}<span class=x>{exp_won:.1f} expected</span></div></div>"
                  f"<div class=stat><div class='v {'pos' if profit >= 0 else 'neg'}'>{_usd(profit)}</div>"
                  f"<div class=l>profit, $100 a bet<span class=x>{_usd(exp_profit)} expected</span></div></div>"
                  f"<div class=stat><div class=v>{american(1 / pbar).replace('-', chr(8722))}</div><div class=l>average odds"
                  f"<span class=x>a {100 * pbar:.0f}% chance</span></div></div></div>")
    tiles = (f"<div class=stats><div class=stat><div class=v>{w}–{lo}{f'–{pu}' if pu else ''}</div><div class=l>won–lost{'–push' if pu else ''}</div></div>"
             f"<div class=stat><div class=v>{_usd(profit)}</div><div class=l>profit from $100 on each ({100 * profit / (100 * n):+.1f}%)</div></div>"
             + (f"<div class=stat><div class=v>{_usd(100 * g['edge'].astype(float).sum())}</div><div class=l>expected profit when listed "
                f"({100 * g['edge'].mean():+.1f}% a bet)</div></div>" if full else
                f"<div class=stat><div class=v>{100 * g['edge'].mean():+.1f}%</div><div class=l>expected return when listed</div></div>") +
             # average odds via the average chance they imply (averaging American odds directly is meaningless)
             f"<div class=stat><div class=v>{american(1 / pbar).replace('-', '−')}</div><div class=l>average odds, "
             f"{'mostly favorites' if pbar > 0.5 else 'mostly underdogs'} ({100 * pbar:.0f}% chance on average)</div></div></div>")
    # every settled bet, newest first, with buttons to show only won, lost or push
    allbets = g.sort_values("kickoff", ascending=False).head(MAX_ROWS)
    simple = lambda res: "won" if res in ("won", "half won") else "lost" if res in ("lost", "half lost") else "push"
    site1 = lambda r: str(r["sites"]).split(",")[0].strip()
    rows = "".join(
        f"<tr data-r={simple(r['result'])} data-lg=\"{e(r['league'])}\" data-st=\"{e(site1(r))}\">"
        f"<td>{pd.Timestamp(r['kickoff']).tz_convert('America/New_York'):%b %-d}</td><td>{e(r['bet'])}<br><span class=kind>{e(r['match'])}</span></td>"
        f"<td>{e(site1(r))}</td><td class=n>{american(float(r['odds']))}</td>"
        f"<td class=n>{e(r['result'])}</td><td class=n>{_usd(float(r['profit']))}</td></tr>"
        for _, r in allbets.iterrows())
    odds_m = lambda d: american(float(d)).replace("-", "\u2212")
    rows_full = "".join(
        f"<tr data-r={simple(r['result'])} data-lg=\"{e(r['league'])}\" data-st=\"{e(site1(r))}\">"
        f"<td>{pd.Timestamp(r['kickoff']).tz_convert('America/New_York'):%b %-d}</td>"
        f"<td>{e(r['bet'])}<span class=kind>{e(r['match'])} \u00b7 {e(site1(r))}</span></td>"
        f"<td class=num>{odds_m(r['odds'])}</td>{_chance(r)}"
        f"<td class='num {'pos' if r['profit'] > 0 else 'neg' if r['profit'] < 0 else ''}'>"
        f"{str(r['result']).capitalize()} {_usd(float(r['profit']))}</td></tr>"
        for _, r in allbets.iterrows())
    recent = "".join(re.sub(r"^<tr [^>]*>", "<tr>", x) for x in re.findall(r"<tr data-r.*?</tr>", rows)[:10])
    if not full:     # homepage: the latest results; the record is in the boxes at the top, the rest on the Results page
        latest = "".join(re.sub(r"^<tr [^>]*>", "<tr>", x) for x in re.findall(r"<tr data-r.*?</tr>", rows_full)[:6])
        return ("<section class=section style=padding-top:0><div class=wrap><h2>How the picks have done.</h2>"
                "<p class=sub>Every bet listed here is saved at the price first shown and settled after the match, assuming $100 on each. "
                "The latest results:</p>"
                f"<style>{BREAKDOWN_CSS}</style>"
                "<div class=tablewrap><table class='bt rec2'><tr><th>Date</th><th>Bet</th><th class=num>Odds</th><th class=num>Chance</th>"
                f"<th class=num>Result on $100</th></tr>{latest}</table></div>"
                "<p class=sub style='margin-top:16px'><a href=\"results.html\">See every result, and how the profit compares with what "
                "the odds expected&nbsp;\u203a</a></p></div></section>")
    counts = {"all": len(allbets), "won": int(w), "lost": int(lo), "push": int(pu)}
    buttons = "".join(f'<button class=rfilt data-f={k}{" aria-pressed=true" if k == "all" else ""}>{lab}<span>{counts[k]}</span></button>'
                      for k, lab in (("all", "All"), ("won", "Won"), ("lost", "Lost"), ("push", "Push")) if k != "push" or pu)
    opts = lambda vals, label: f"<option value=''>{label}</option>" + "".join(f"<option>{e(v)}</option>" for v in vals)
    leagues = sorted(allbets["league"].dropna().unique())
    sites = sorted({site1(r) for _, r in allbets.iterrows()})
    filt = (f"<style>.rfilts{{display:flex;flex-wrap:wrap;gap:8px;align-items:center;margin:18px 0 10px}}"
            ".rfilt{font:inherit;font-size:15px;border:0;border-radius:var(--r);padding:8px 16px;background:var(--bg2);color:var(--ink);cursor:pointer}"
            ".rfilt span{margin-left:7px;color:var(--muted);font-size:13px}.rfilt[aria-pressed=true]{background:var(--ink);color:var(--bg)}"
            ".rfilt[aria-pressed=true] span{color:inherit;opacity:.7}"
            ".rsel{font:inherit;font-size:15px;padding:7px 12px;border-radius:var(--r);border:1px solid var(--line);background:var(--bg);color:var(--ink)}"
            ".rcount{font-size:13px;color:var(--muted);margin:6px 0 0}.rmore{font:inherit;font-size:15px;margin:12px 0 0;border:1px solid var(--line);"
            "border-radius:var(--r);padding:8px 18px;background:var(--bg);color:var(--ink);cursor:pointer}"
            "html:not(.js) .rfilts,html:not(.js) .rmore,html:not(.js) .rcount{display:none}</style>"
            f"<div class=rfilts role=group aria-label='Filter bets'>{buttons}"
            f"<select class=rsel id=rlg aria-label=League>{opts(leagues, 'All leagues')}</select>"
            f"<select class=rsel id=rst aria-label=Site>{opts(sites, 'All sites')}</select></div>")
    js = ("<script>document.documentElement.classList.add('js');(function(){var PAGE=15,shown=PAGE,f='all',rows=[].slice.call(document.querySelectorAll('tr[data-r]')),"
          "lg=document.getElementById('rlg'),st=document.getElementById('rst'),more=document.getElementById('rmore'),cnt=document.getElementById('rcount');"
          "function apply(){var n=0;rows.forEach(function(t){var ok=(f==='all'||t.dataset.r===f)&&(!lg.value||t.dataset.lg===lg.value)"
          "&&(!st.value||t.dataset.st===st.value);if(ok)n++;t.hidden=!ok||n>shown});"
          "var big=shown>PAGE;more.hidden=n<=PAGE;more.textContent=big?'Show fewer':'Show all '+n+' bets';"
          "cnt.textContent=n?'Showing '+Math.min(n,shown)+' of '+n+' bets':'No bets match these filters.'}"
          "document.querySelectorAll('.rfilt').forEach(function(b){b.addEventListener('click',function(){"
          "document.querySelectorAll('.rfilt').forEach(function(x){x.setAttribute('aria-pressed',x===b?'true':'false')});"
          "f=b.dataset.f;shown=PAGE;apply()})});"
          "lg.addEventListener('change',function(){shown=PAGE;apply()});st.addEventListener('change',function(){shown=PAGE;apply()});"
          "more.addEventListener('click',function(){if(shown>PAGE){shown=PAGE;apply();"
          "document.getElementById('rall').scrollIntoView({behavior:'smooth'})}else{shown=1e9;apply()}});apply()})()</script>")
    other = int(L["result"].isin(["not graded", "no stats found"]).sum())
    note = (" Player bets, and corner or card bets outside the six leagues (Premier League, Championship, La Liga, "
            "Bundesliga, Serie A, Ligue 1), aren't counted, because there's no free record of how they ended "
            f"({other} bet{'' if other == 1 else 's'} so far)." if other else "")
    return (f"<section class=section style=padding-top:0><div class=wrap><h2>How the picks have done.</h2><p class=sub>{intro}</p>"
            f"{tiles_full if full else tiles}"
            + (luck_line(g) if full else "")
            + ("<div class=chart-wrap style='margin:22px 0 6px'>" + profit_chart(g) + "</div>" if full else "")
            + (f"<p class=note>{note.strip()}</p>" if full and note else "" if full else
               f"<p class=note>Wins and losses swing a lot over a few dozen bets, so the profit figure means little until there are "
               f"several hundred.{note}</p>")
            + (f"<h3 class=tally id=rall>Every settled bet</h3>{filt}{CHANCE_NOTE}"
               f"<div class=tablewrap><table class='bt rec2'><tr><th>Date</th><th>Bet</th><th class=num>Odds</th><th class=num>Chance</th>"
               f"<th class=num>Result on $100</th></tr>{rows_full}</table></div>"
               f"<p class=rcount id=rcount></p><button class=rmore id=rmore hidden>Show more</button>{js}"
 if full else
               f"<h3 class=tally>Latest results</h3><div class=tablewrap><table class=rec><tr><th>Date</th><th>Bet</th><th>Site</th><th class=n>Odds</th>"
               f"<th class=n>Result</th><th class=n>Profit on $100</th></tr>{recent}</table></div>"
               f"<p class=sub style='margin-top:18px'><a href=\"results.html\">See all {len(allbets)} bets, and filter by won or lost&nbsp;›</a></p>")
            + "</div></section>")


def _var(g: pd.DataFrame) -> pd.Series:
    """Variance of each bet's profit at $100 if its chance is right: p(1 - p)(100 x decimal odds)^2."""
    p, o = g["chance"].astype(float), g["odds"].astype(float)
    return p * (1 - p) * (100 * o) ** 2


def luck(g: pd.DataFrame, cluster: bool = True) -> tuple[float, float]:
    """(expected profit, standard deviation) for a group of settled bets, if every chance is right. With cluster,
    bets on the same match are treated as moving together (a cautious upper bound on the spread)."""
    exp = float(100 * g["edge"].astype(float).sum())
    if not cluster:
        return exp, float(np.sqrt(_var(g).sum()))
    sd_each = np.sqrt(_var(g))
    return exp, float(np.sqrt((sd_each.groupby(g["id"]).sum() ** 2).sum()))


def luck_line(g: pd.DataFrame) -> str:
    """All-time: how unusual is the gap between actual and expected profit, in plain words."""
    from math import erf, sqrt
    if len(g) < 30:
        return ""
    exp, sd = luck(g, cluster=False)
    act = float(g["profit"].sum())
    z = (act - exp) / sd if sd else 0.0
    p = 0.5 * (1 + erf(-abs(z) / sqrt(2)))          # one side: this far behind (or ahead) or more
    k = max(2, round(1 / p)) if p > 0 else 1000
    gap = _usd(abs(act - exp)).lstrip("+").replace("\u2212", "")
    if abs(z) < 1.96:
        side = "behind" if act < exp else "ahead of"
        way = "badly" if act < exp else "well"
        return (f"<p class=note>That\u2019s {gap} {side} expectation. If every chance was right, about 1 record in {k} with "
                f"these same bets would do this {way} or {'worse' if act < exp else 'better'}. That\u2019s within normal luck, so it "
                f"doesn\u2019t show the picks are bad{', or that they\u2019re good' if act < exp else ''}. With an expected edge this small, profit alone "
                f"can\u2019t show skill for many thousands of bets.</p>")
    return (f"<p class=note>That\u2019s {gap} {'behind' if act < exp else 'ahead of'} expectation, outside the normal range of luck: "
            f"fewer than 1 record in 40 would land this far {'behind' if act < exp else 'ahead'} if every chance was right.</p>")


def profit_chart(g: pd.DataFrame) -> str:
    """Running profit from $100 on every settled bet, day by day, against the profit the odds said to expect."""
    from . import viz
    if len(g) < 5:
        return ""
    day = pd.to_datetime(g["kickoff"], utc=True).dt.tz_convert("America/New_York").dt.date
    by = pd.DataFrame({"day": pd.to_datetime(day.values), "a": g["profit"].astype(float).values,
                       "e": 100 * g["edge"].astype(float).values, "v": _var(g).values}).groupby("day")[["a", "e", "v"]].sum()
    days = pd.date_range(by.index.min() - pd.Timedelta(days=1), by.index.max())       # start from $0 the day before
    by = by.reindex(days, fill_value=0).cumsum()
    actual, expected = by["a"].round(2).tolist(), by["e"].round(2).tolist()
    sd = np.sqrt(by["v"])                       # the normal range of luck: expected ± 1.96 standard deviations
    band = {"lo": (by["e"] - 1.96 * sd).round(2).tolist(), "hi": (by["e"] + 1.96 * sd).round(2).tolist(), "color": "b"}
    labels = [f"{d:%b %-d}" for d in days]
    step = max(1, round(len(days) / 6))
    ticks = [lab if (len(days) - 1 - i) % step == 0 else "" for i, lab in enumerate(labels)]   # always label the last day
    return viz.chart("profit", "Actual profit against expected",
                     "Blue: what $100 on every bet has made. Orange: what the odds said to expect. The shaded band is the normal "
                     "range of luck: if the chances are right, 19 records in 20 would land inside it.",
                     {"type": "line", "x": labels, "ticks": ticks, "fmt": "usd", "zero": True, "band": band,
                      "series": [{"name": f"actual {actual[-1]:+,.0f}".replace("+", "+$").replace("-", "−$"), "values": actual, "color": "a"},
                                 {"name": f"expected {expected[-1]:+,.0f}".replace("+", "+$").replace("-", "−$"), "values": expected, "color": "b"}]},
                     viz._table(["Day", "Actual profit", "Expected profit"],
                                [[labels[i], f"{actual[i]:+,.0f}", f"{expected[i]:+,.0f}"] for i in range(len(days))][::-1]))


BREAKDOWN_CSS = (".bt{width:100%;border-collapse:collapse;font-size:14px;margin:6px 0 18px}"
                 ".bt th,.bt td{padding:7px 8px;border-bottom:1px solid var(--hair);text-align:left}"
                 ".bt .num{text-align:right;font-variant-numeric:tabular-nums;white-space:nowrap}"
                 ".bt th{font-size:12px;text-transform:uppercase;letter-spacing:.5px;color:var(--ink2)}"
                 ".bt .pos{color:var(--good)}.bt .neg{color:var(--bad,#c5221f)}.bt .muted{color:var(--muted)}"
                 ".lw .pos,.best .pos{color:var(--good)}.lw .neg{color:var(--bad,#c5221f)}"
                 ".best .b{font-size:17px;font-weight:600;margin:6px 0 4px;line-height:1.3;color:var(--ink)}"
                 ".lw .x{display:block;color:var(--muted);font-size:12.5px;margin-top:3px}.stats.lw{grid-template-columns:repeat(3,1fr)}.stats.lw2{grid-template-columns:repeat(2,1fr)}.lw .arr{color:var(--muted);font-weight:400}.lw .e{font:500 14px var(--sans);color:var(--muted);margin-left:8px;letter-spacing:0}"
                 "@media (max-width:640px){.stats.lw .stat .v{font-size:21px;white-space:nowrap}.lw .e{display:block;margin:2px 0 0;font-size:12px}.lw .stat .l{font-size:11.5px}}"
                 ".lwrow{display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap;margin:12px 0 4px}"
                 ".lwbtn{background:none;border:0;padding:0;font:inherit;font-size:15px;color:var(--link);cursor:pointer}"
                 ".cnote{font-size:13px;color:var(--muted);margin:4px 0 10px;line-height:1.45}.cnote b{color:var(--ink2);font-weight:600}"
                 ".cnote .pos{color:var(--good)}.cnote .neg{color:var(--bad,#c5221f)}"
                 ".vd{display:block;font:12px var(--sans);color:var(--muted);margin-top:1px}"
                 ".lwall{margin-top:10px}.lwall td:first-child .muted{display:block;font-size:12px}"
                 ".best .b span{font-family:var(--mono);margin-left:6px}"
                 ".dots{display:flex;flex-wrap:wrap;gap:6px;margin:0}.dots button{font:600 12px var(--mono);border:0;cursor:pointer;padding:3px 7px;border-radius:4px;"
                 "background:var(--hair);color:var(--bg);transition:transform .12s,filter .12s}.dots button:hover{transform:translateY(-1px);filter:brightness(1.12)}"
                 ".dots button:focus-visible{outline:2px solid var(--link);outline-offset:2px}"
                 "tr.hl td,.bt.rec2 tr.hl{background:color-mix(in srgb,var(--link) 24%,transparent)!important}"
                 ".dots .w{background:var(--good)}.dots .l{background:var(--bad,#c5221f)}"
                 "@media (max-width:600px){.stats.hu{grid-template-columns:1fr}.stats.hu .e{display:inline}}"
                 ".bth{margin:16px 0 4px;font-size:16px}.tw{overflow-x:auto}.bt.odds td:first-child .muted{display:block;font-size:12px}"
                 "@media (max-width:600px){.bt{font-size:13px}.bt th,.bt td{padding:7px 6px}.bt th{font-size:11px;white-space:normal}"
                 ".bt th:nth-child(3),.bt td:nth-child(3){display:none}.bt td .muted{display:block;font-size:12px}.bt .num{white-space:normal}}"
                 ".rec2 .kind{display:block;font-size:12px;color:var(--muted)}.bt.rec2 td:first-child{white-space:nowrap;color:var(--muted)}"
                 "@media (max-width:600px){.bt.rec2,.bt.rec2 tbody{display:block}.bt.rec2 tr:first-child{display:none}"
                 ".bt.rec2 tr{display:grid;grid-template-columns:auto auto auto 1fr auto;column-gap:5px;row-gap:2px;padding:10px 12px;border-bottom:1px solid var(--hair)}"
                 ".bt.rec2 td{display:block;padding:0;border:0;background:none!important;font-size:13px;color:var(--muted);white-space:nowrap;text-align:left}"
                 ".bt.rec2 td:nth-child(2){grid-column:1/5;grid-row:1;font-size:15px;color:var(--ink);white-space:normal}"
                 ".bt.rec2 td:nth-child(5){grid-column:5;grid-row:1;text-align:right;font-family:var(--mono)}"
                 ".bt.rec2 .pos{color:var(--good)}.bt.rec2 .neg{color:var(--bad,#c5221f)}"
                 ".bt.rec2 td:nth-child(1)::after,.bt.rec2 td:nth-child(3)::after{content:' \u00b7'}"
                 ".bt.rec2 td:nth-child(4){grid-column:3/5}.bt.rec2 td:nth-child(4)::after{content:' chance'}.bt.rec2 tr[hidden]{display:none}}")
# Tapping a square under "Last week" opens the table, scrolls to that bet and highlights it for a moment.
DOTS_JS = ("<script>document.addEventListener('click',function(ev){var d=ev.target.closest&&ev.target.closest('.dots button');if(!d)return;"
           "var sec=d.closest('section'),all=sec.querySelector('.lwall'),b=sec.querySelector('.lwbtn');"
           "if(all&&all.hidden){all.hidden=false;if(b)b.textContent=b.dataset.hide}"
           "var tr=sec.querySelector('tr[data-i=\"'+d.dataset.i+'\"]');if(!tr)return;"
           "tr.scrollIntoView({behavior:'smooth',block:'center'});tr.classList.add('hl');"
           "setTimeout(function(){tr.classList.remove('hl')},1800)})</script>")
CHANCE_NOTE = ("<p class=cnote><b>Chance:</b> how likely each bet was to win, from the odds of every site that priced it (2 to 7 sites), with their margins removed. "
               "An arrow shows how that changed by the last check before kickoff: <span class=pos>green</span> if it went up, "
               "<span class=neg>red</span> if it went down.</p>")
SETTLED = ["won", "lost", "push", "half won", "half lost"]


def bet_type(kind: str) -> str:
    if kind == "result":
        return "Match result"
    if kind in ("totals", "alternate_totals", "alternate_team_totals"):
        return "Total goals"
    if kind in ("spreads", "alternate_spreads"):
        return "Goal handicap"
    if "corner" in kind:
        return "Corners"
    if "card" in kind:
        return "Cards"
    if kind == "draw_no_bet":
        return "Draw no bet"
    return "Other"


def _verdict(x: pd.DataFrame, min_n: int) -> str:
    """Average profit per $100 with a plain-words verdict: is the group's profit outside the range expected 99 times in
    100 if its chances were right (bets on the same match counted as moving together)?"""
    if len(x) < min_n:
        return "<span class=vd>too few bets</span>"
    exp, sd = luck(x)
    act = float(x["profit"].sum())
    z = (act - exp) / sd if sd else 0.0
    word = "ahead of expected" if z > 2.576 else "behind expected" if z < -2.576 else "within normal luck"
    return f"{_usd(act / len(x))}<span class=vd>{word}</span>"


def breakdown_html(L: pd.DataFrame, min_n: int = 5) -> str:
    """Results page: settled bets by the site that paid the best price and by kind of bet, with each
    group's return per $100 bet and its 95% range (bootstrap), so small groups aren't over-read."""
    from .efficiency import mean_ci
    g = L[L["result"].isin(SETTLED)].copy()
    if len(g) < 10:
        return ""
    g["site"] = g["sites"].astype(str).str.split(", ").str[0]
    g["type"] = g["kind"].astype(str).map(bet_type)

    def table(col, head):
        rows = []
        for name, x in sorted(g.groupby(col), key=lambda kv: -len(kv[1])):
            w = int(x["result"].isin(["won", "half won"]).sum()); lo = int(x["result"].isin(["lost", "half lost"]).sum())
            ret = _verdict(x, min_n)
            cls = "pos" if x["profit"].sum() >= 0.5 else "neg" if x["profit"].sum() <= -0.5 else ""
            rows.append(f"<tr><td>{html.escape(str(name))}</td><td class=num>{len(x)}</td><td class=num>{w}–{lo}</td>"
                        f"<td class='num {cls}'>{_usd(x['profit'].sum())}</td><td class=num>{ret}</td></tr>")
        return (f"<div class=tw><table class=bt><tr><th>{head}</th><th class=num>Bets</th><th class=num>Won–lost</th>"
                f"<th class=num>Profit</th><th class=num>Per $100</th></tr>{''.join(rows)}</table></div>")

    return (f"<section class=section><div class=wrap><h2>By site, bet type and odds.</h2>"
            f"<p class=sub>Settled bets grouped by the site that paid the best price, by kind of bet, and by the odds. Per $100 is "
            f"the average profit on each $100 bet. <b>Within normal luck</b> means the group\u2019s profit is about what luck alone could produce if the chances "
            f"were right; a group only shows <b>ahead of expected</b> or <b>behind expected</b> when luck alone would almost never "
            f"explain it. "
            f"Groups with fewer than {min_n} bets aren't judged.</p>"
            f"<h4 class=bth>By site</h4>{table('site', 'Site')}<h4 class=bth>By bet type</h4>{table('type', 'Bet type')}"
            f"{odds_table(g, min_n)}</div></section>")


HEAVY_RULE = pd.Timestamp("2026-11-09", tz="America/New_York")   # heavy favorites need +$3 per $100 from this date
ODDS_BANDS = [("Heavy favorites", "−600 or shorter", 1.0, 1 + 100 / 600),
              ("Favorites", "−599 to −200", 1 + 100 / 600, 1.5),
              ("Mild favorites", "−199 to −101", 1.5, 2.0),
              ("Underdogs", "+100 or longer", 2.0, np.inf)]


def odds_band(dec: float) -> str:
    for name, _, lo, hi in ODDS_BANDS:
        if lo < dec <= hi + 1e-9:
            return name
    return ODDS_BANDS[-1][0]


def odds_table(g: pd.DataFrame, min_n: int = 5) -> str:
    """Settled bets by odds band: wins against the wins the odds' chances expected, and the return per
    $100 against the return the edge expected. Tests the research finding that long shots do worst."""
    from .efficiency import mean_ci
    g = g.assign(band=g["odds"].astype(float).map(odds_band))
    rows = []
    for name, label, _, _ in ODDS_BANDS:
        x = g[g["band"] == name]
        if not len(x):
            continue
        w = int(x["result"].isin(["won", "half won"]).sum())
        exp_w = x["chance"].astype(float).sum()
        exp = 100 * x["edge"].astype(float).mean()
        lo = int(x["result"].isin(["lost", "half lost"]).sum())
        act = _verdict(x, min_n)
        rows.append(f"<tr><td>{name}<span class=muted>{label}</span></td><td class=num>{len(x)}</td>"
                    f"<td class=num>{w} <span class=muted>expected {exp_w:.0f}</span></td>"
                    f"<td class=num>{_usd(exp)}</td><td class=num>{act}</td></tr>")
    return (f"<h4 class=bth>By odds</h4><div class=tw><table class='bt odds'><tr><th>Odds</th><th class=num>Bets</th>"
            f"<th class=num>Won</th><th class=num>Expected per $100</th><th class=num>Actual per $100</th></tr>"
            f"{''.join(rows)}</table></div>"
            f"<p class=note>Expected: what the odds and the consensus chance said each bet should return when it was listed. "
            f"The research found long shots are the most overpriced bets in general; this table shows over time whether that holds for these picks too. "
            f"{_heavy_note(g)}</p>"
            f"<p class=note>\u201cWithin normal luck\u201d means the group\u2019s profit is inside the range you\u2019d expect 99 times "
            f"in 100 if the chances were right. With this many groups, a looser rule would flag one by luck alone, so a stricter "
            f"rule is used.</p>")


def _heavy_note(g: pd.DataFrame) -> str:
    """By odds: when the heavy favorites (shorter than -600) were listed, worded from the data, not assumed."""
    from .site import HEAVY_FAV
    h = g[g["odds"].astype(float) < HEAVY_FAV]
    if not len(h):
        return ""
    after = int((pd.to_datetime(h["flagged_at"], utc=True) >= HEAVY_RULE).sum())
    n = len(h)
    if after == 0:
        return (f"All {n} heavy favorites date from before {HEAVY_RULE:%B %-d}, when they only needed a small edge to be listed. "
                f"Since then they need at least $3 per $100, and none has qualified.")
    return (f"{n - after} of the {n} heavy favorites date from before {HEAVY_RULE:%B %-d}, when they only needed a small edge "
            f"to be listed. Since then they need at least $3 per $100.")


def _chance(r) -> str:
    """The bet's chance when listed, and at the last check before kickoff when that moved: "57% → 62%"."""
    c0 = round(100 * float(r["chance"]))
    lc = r["last_chance"] if pd.notna(r.get("last_chance")) else r["chance"]
    c1 = round(100 * float(lc))
    if c1 == c0:
        return f"<td class=num>{c0}%</td>"
    return f"<td class=num>{c0}% <span class={'pos' if c1 > c0 else 'neg'}>\u2192 {c1}%</span></td>"


def _held_line(good: int, n_chk: int, n: int) -> str:
    """Last week: how many of the bets checked again before kickoff were still a better price than expected.
    Bets with no second check before kickoff are counted apart rather than as a pass."""
    if not n_chk:
        return "<p class=cnote style='margin:10px 0 0'>None of these bets was checked again before kickoff.</p>"
    lead = f"All {good}" if good == n_chk and good > 1 else f"{good} of {n_chk}"
    rest = "" if n_chk == n else f" The other {n - n_chk} {'was' if n - n_chk == 1 else 'were'} not checked again."
    return (f"<p class=cnote style='margin:10px 0 0'><b>{lead}</b> checked again before kickoff still beat "
            f"what\u2019s expected at the last check.{rest}</p>")


def sign_p(k: int, n: int) -> float:
    """Two-sided sign test: how often a coin would split n tosses at least this unevenly."""
    from math import comb
    if n == 0:
        return 1.0
    lo = min(k, n - k)
    return min(1.0, 2 * sum(comb(n, i) for i in range(lo + 1)) / 2 ** n)


def last_week_html(L: pd.DataFrame, now: pd.Timestamp) -> str:
    """Results page: last week, Sunday to Saturday (New York time), so it's the same week all week."""
    g = L[L["result"].isin(SETTLED)].copy()
    if not len(g):
        return ""
    et = "America/New_York"
    today = now.tz_convert(et).normalize()
    end = today - pd.Timedelta(days=(today.dayofweek + 1) % 7)       # this week's Sunday
    end = end.tz_localize(None).tz_localize(et)                      # midnight, even across a clock change
    start = (end.tz_localize(None) - pd.Timedelta(days=7)).tz_localize(et)
    ko = pd.to_datetime(g["kickoff"], utc=True).dt.tz_convert(et)
    w = g[(ko >= start) & (ko < end)]
    if not len(w):
        return ""
    won = int(w["result"].isin(["won", "half won"]).sum())
    last = (end - pd.Timedelta(days=1))
    profit = float(w["profit"].sum())
    exp_won = float(w["chance"].sum())                       # a 57% bet counts as 0.57 of a win
    exp_profit = float((100 * w["edge"]).sum())              # each bet's expected profit when listed
    rechecked = pd.to_datetime(w["last_checked"], utc=True) > pd.to_datetime(w["flagged_at"], utc=True)
    n_chk = int(rechecked.sum())
    good = int((w.loc[rechecked, "last_value"].astype(float) > 0).sum())
    tone = "pos" if profit >= 0 else "neg"
    w = w.assign(_ko=ko[w.index]).sort_values("_ko")
    e = html.escape
    odds = lambda d: american(float(d)).replace("-", "\u2212")
    res = lambda r: "w" if r in ("won", "half won") else "l" if r in ("lost", "half lost") else "p"
    dots = "".join(f"<button type=button class={res(r)} data-i={i} title='{e(str(b))}: {r}' aria-label='{e(str(b))}, {r}. Show this bet'>{odds(o)}</button>"
                   for i, (b, r, o) in enumerate(zip(w["bet"], w["result"], w["odds"])))
    rows = []
    for i, (_, r) in enumerate(w.iterrows()):
        rows.append(f"<tr data-i={i}><td>{r['_ko']:%b %-d}</td><td>{e(str(r['bet']))}<span class=kind>{e(str(r['match']))} \u00b7 {e(str(r['sites']).split(',')[0].strip())}</span></td>"
                    f"<td class=num>{odds(r['odds'])}</td>{_chance(r)}"
                    f"<td class='num {'pos' if r['profit'] > 0 else 'neg' if r['profit'] < 0 else ''}'>"
                    f"{str(r['result']).capitalize()} {_usd(r['profit'])}</td></tr>")
    table = ("<div class=tw><table class='bt rec2'><tr><th>Date</th><th>Bet</th><th class=num>Odds</th><th class=num>Chance</th>"
             f"<th class=num>Result</th></tr>{''.join(rows)}</table></div>")
    btn = ("this.parentNode.nextElementSibling.hidden=!this.parentNode.nextElementSibling.hidden;"
           "this.textContent=this.parentNode.nextElementSibling.hidden?this.dataset.show:this.dataset.hide")
    noun = "the bet" if len(w) == 1 else f"the {len(w)} bets"
    return (f"<section class=section style='padding-top:26px;padding-bottom:0'><div class=wrap><h2>Last week.</h2>"
            f"<p class=sub>{start.strftime('%b %-d')} \u2013 {last.strftime('%b %-d')} \u00b7 {len(w)} bets settled</p>"
            f"<div class='stats lw lw2'><div class=stat><div class=v>{won} of {len(w)}</div><div class=l>won<span class=x>{exp_won:.1f} expected</span></div></div>"
            f"<div class=stat><div class='v {tone}'>{_usd(profit)}</div>"
            f"<div class=l>profit, $100 a bet<span class=x>{_usd(exp_profit)} expected</span></div></div></div>"
            f"{_held_line(good, n_chk, len(w))}"
            f"<div class=lwrow><div class=dots aria-label='Each bet in kickoff order with its odds: green won, red lost'>{dots}</div>"
            f"<button type=button class=lwbtn data-show=\"Show {noun} \u203a\" data-hide=\"Hide {noun}\" onclick=\"{btn}\">Show {noun} \u203a</button></div>"
            f"<div class=lwall hidden>{CHANCE_NOTE}{table}</div>"
            f"<p class=cnote style='margin:12px 0 0'><a href=\"{week_file(start.tz_localize(None))}\">Every week \u203a</a></p>"
            f"<div style='height:18px'></div></div></section>{DOTS_JS}")


CSV_COLS = {"flagged_at": "listed_at", "kickoff": "kickoff", "league": "league", "match": "match", "bet": "bet",
            "sites": "best_site", "odds": "decimal_odds", "chance": "expected_chance", "edge": "expected_return",
            "last_checked": "last_checked", "last_value": "expected_return_at_last_check", "result": "result",
            "profit": "profit_per_100"}


def csv_export(L: pd.DataFrame, path: Path) -> None:
    """docs/track-record.csv: every bet the site has listed, for anyone to check the record themselves."""
    d = L[list(CSV_COLS)].rename(columns=CSV_COLS).sort_values("listed_at")
    d.to_csv(path, index=False, float_format="%.4f")


def held_up_html(L: pd.DataFrame, now: pd.Timestamp) -> str:
    """Results page: of the bets whose match has started and that were checked again after being listed, how many were
    still a better price than the consensus at the last check before kickoff."""
    ko = pd.to_datetime(L["kickoff"], utc=True)
    lc = pd.to_datetime(L["last_checked"], utc=True)
    fl = pd.to_datetime(L["flagged_at"], utc=True)
    d = L[(ko < now) & (lc > fl)]
    if len(d) < 5:
        return ""
    n_held = int((d["last_value"].astype(float) > 0).sum())
    hours = float((ko - lc)[d.index].dt.total_seconds().median() / 3600)
    pct = lambda x: f"{100 * x:+.1f}%".replace("-", "\u2212")
    before, after = float(d["edge"].astype(float).mean()), float(d["last_value"].astype(float).mean())
    c0, c1 = float(d["chance"].astype(float).mean()), float(d["last_chance"].astype(float).mean())
    dchg = d["last_chance"].astype(float) - d["chance"].astype(float)
    n_tow, n_away = int((dchg > 0.0005).sum()), int((dchg < -0.0005).sum())
    p = sign_p(n_tow, n_tow + n_away)
    if p > 0.05:
        verdict = (f"{n_tow} moved toward the pick and {n_away} moved away. That split could easily happen by chance, "
                   f"so it\u2019s too early to tell whether the picks beat the market.")
    else:
        way = "toward" if n_tow > n_away else "away from"
        verdict = (f"{n_tow} moved toward the pick and {n_away} moved away (the rest didn\u2019t move). A split this uneven would happen by chance "
                   f"less than {max(1, round(100 * p))}% of the time, so the market really did move {way} the picks.")
    return (f"<section class=section style='padding-top:26px;padding-bottom:0'><div class=wrap><h2>Did the picks beat the market?</h2>"
            f"<p class=sub>A few dozen wins and losses are mostly luck. A better test is whether the other sites had moved toward "
            f"each pick by the last check before kickoff.</p>"
            f"<div class='stats lw hu'><div class=stat><div class=v>{n_tow} of {n_tow + n_away}</div>"
            f"<div class=l>moved toward the pick by the last check<span class=x>{n_held} of {len(d)} still a good bet</span></div></div>"
            f"<div class=stat><div class=v>{100 * c0:.0f}% <span class=arr>\u2192</span> {100 * c1:.0f}%</div>"
            f"<div class=l>average chance when listed, then at the last check</div></div>"
            f"<div class=stat><div class='v {'pos' if after > 0 else 'neg'}'>{pct(before)} <span class=arr>\u2192</span> {pct(after)}</div>"
            f"<div class=l>average expected return, when listed, then at the last check</div></div></div>"
            f"<p class=note>{verdict} Odds are checked once a day, and the last check is usually about "
            f"{hours:.0f} hours before kickoff. Picks that weren\u2019t checked again before kickoff are left out "
            f"({int(((ko < now) & ~(lc > fl)).sum())} so far).</p></div></section>")


def _weeks(L: pd.DataFrame) -> pd.DataFrame:
    """Settled bets with the Sunday (New York time) that starts their week."""
    g = L[L["result"].isin(SETTLED)].copy()
    ko = pd.to_datetime(g["kickoff"], utc=True).dt.tz_convert("America/New_York")
    g["wk"] = pd.to_datetime(ko.dt.date) - pd.to_timedelta(((ko.dt.dayofweek + 1) % 7).values, unit="D")
    return g


def week_file(wk) -> str:
    return f"week-{pd.Timestamp(wk):%Y-%m-%d}.html"


def week_pages(L: pd.DataFrame, stamp: str) -> dict:
    """docs/week-YYYY-MM-DD.html: one page per finished week (Sunday to Saturday), with a list of every week."""
    from . import theme
    from .site import CSS
    g = _weeks(L)
    today = pd.Timestamp.now(tz="America/New_York").tz_localize(None).normalize()
    this_sunday = today - pd.Timedelta(days=(today.dayofweek + 1) % 7)
    weeks = sorted(w for w in g["wk"].unique() if pd.Timestamp(w) < this_sunday)
    if not weeks:
        return {}
    rows = ""
    for wk in reversed(weeks):
        G = g[g["wk"] == wk]
        p, end = float(G["profit"].sum()), pd.Timestamp(wk) + pd.Timedelta(days=6)
        rows += (f"<a class=wkrow href=\"{week_file(wk)}\" data-wk=\"{week_file(wk)}\"><span>{pd.Timestamp(wk):%b %-d} \u2013 {end:%b %-d}</span>"
                 f"<span>{int(G['result'].isin(['won', 'half won']).sum())} of {len(G)} won</span>"
                 f"<span class={'pos' if p >= 0 else 'neg'}>{_usd(p)}</span>"
                 f"<span class=muted>expected {_usd(100 * float(G['edge'].sum()))}</span></a>")
    css = (".wkrow{display:grid;grid-template-columns:1.3fr 1fr .8fr 1fr;gap:10px;padding:12px 4px;border-bottom:1px solid var(--hair);"
           "color:inherit;text-decoration:none;font-size:15px}.wkrow span:nth-child(n+3){text-align:right;font-family:var(--mono)}"
           ".wkrow.cur{font-weight:600}.wkrow .pos{color:var(--good)}.wkrow .neg{color:var(--bad,#c5221f)}"
           ".wkrow .muted{color:var(--muted);font-size:13px}.wknav{display:flex;justify-content:space-between;margin:6px 0 0;font-size:15px}"
           "@media (max-width:560px){.wkrow{grid-template-columns:1fr auto auto;font-size:14px}.wkrow span:nth-child(4){display:none}}")
    out = {}
    for i, wk in enumerate(weeks):
        wk = pd.Timestamp(wk)
        end = wk + pd.Timedelta(days=6)
        G = g[g["wk"] == wk]
        won, lost = int(G["result"].isin(["won", "half won"]).sum()), int(G["result"].isin(["lost", "half lost"]).sum())
        body = last_week_html(L, (wk + pd.Timedelta(days=7)).tz_localize("America/New_York"))
        body = body.replace("<h2>Last week.</h2>", "<h2>The week in numbers.</h2>", 1)
        body = re.sub(r"<p class=sub>[^<]*bets? settled</p>", "", body, count=1)
        body = body.replace("<div class=lwall hidden>", "<div class=lwall>", 1)
        body = re.sub(r"<button type=button class=lwbtn.*?</button>", "", body, flags=re.S)
        prev = (f"<a href=\"{week_file(weeks[i - 1])}\">\u2039 {pd.Timestamp(weeks[i - 1]):%b %-d} \u2013 "
                f"{pd.Timestamp(weeks[i - 1]) + pd.Timedelta(days=6):%b %-d}</a>" if i else "<span></span>")
        nxt = (f"<a href=\"{week_file(weeks[i + 1])}\">{pd.Timestamp(weeks[i + 1]):%b %-d} \u2013 "
               f"{pd.Timestamp(weeks[i + 1]) + pd.Timedelta(days=6):%b %-d} \u203a</a>" if i + 1 < len(weeks) else "<span></span>")
        lede = (f"{len(G)} bet{'s' if len(G) != 1 else ''} settled: {won} won, {lost} lost, {_usd(float(G['profit'].sum()))} "
                f"from $100 on each. The odds expected {_usd(100 * float(G['edge'].sum()))}.")
        rows_here = rows.replace(f"class=wkrow href=\"{week_file(wk)}\"", f"class='wkrow cur' href=\"{week_file(wk)}\"")
        title = f"Week of {wk:%b %-d} \u2013 {end:%b %-d}"
        out[week_file(wk)] = f"""<!doctype html><html lang=en><head>{theme.HEAD}
{theme.meta(week_file(wk), f"{title} · Today's Soccer Bets", lede)}
<style>{CSS}{BREAKDOWN_CSS}{css}</style></head><body>
{theme.nav("results")}
<section class=hero><div class=wrap><p class=eyebrow>Weekly recap</p><h1>{title}.</h1>
<p class=lede>{lede}</p><div class=wknav>{prev}{nxt}</div></div></section>
{body}
<section class=section><div class=wrap><h2>Every week.</h2>{rows_here}
<p class=sub style="margin-top:18px"><a href="results.html">All results ›</a></p></div></section>
{theme.footer()}
</body></html>"""
    return out


def results_page(L: pd.DataFrame, stamp: str) -> str:
    """docs/results.html: the full track record."""
    from . import theme, viz
    from .site import CSS
    body = html_section(L, full=True) or ("<section class=section style=padding-top:0><div class=wrap>"
                                          "<p class=sub>No bets recorded yet.</p></div></section>")
    body = body.replace("<h2>How the picks have done.</h2>", "<h2>All time.</h2>", 1)
    body = body.replace("<section class=section style=padding-top:0>", "<section class=section style=padding-top:26px>", 1)
    body = body.replace("Every bet listed on this page since", "Every bet listed on the homepage since", 1)
    body = body.replace("Profit assumes $100 on each bet.",
                        "Profit assumes $100 on each bet. <a href=track-record.csv download>Download every bet (CSV)</a>.", 1)
    now = pd.Timestamp.now(tz="America/New_York")
    held = held_up_html(L, now)
    cut = body.find("<h3 class=tally id=rall>")
    body = last_week_html(L, now) + (body[:cut] + "</div></section>" + held + "<section class=section style=padding-top:26px><div class=wrap>" + body[cut:]
                                     if cut > 0 and held else body + held) + breakdown_html(L)
    return f"""<!doctype html><html lang=en><head>{theme.HEAD}
{theme.meta("results.html", "Results: how every pick has done · Today's Soccer Bets",
            "Every bet listed on Today's Soccer Bets, saved at the price shown and settled from the final score.")}
<style>{CSS}{viz.CSS}{BREAKDOWN_CSS}</style></head><body>
{theme.nav("results")}
<section class=hero><div class=wrap>
<p class=eyebrow>Track record</p>
<h1>How every pick has done.</h1>
<p class=lede>Every bet this site has listed, and whether it won.</p>
{theme.updated(stamp)}
</div></section>
{body}
{theme.footer()}
<script>{viz.JS}</script>
</body></html>"""


def headline(L: pd.DataFrame) -> dict | None:
    """The record so far for the top of the homepage: bets won and lost, how many were settled, the profit at $100 a
    bet and the day the first one was listed."""
    g = L[L["result"].isin(SETTLED)] if len(L) else L
    if not len(g):
        return None
    return {"won": int(g["result"].isin(["won", "half won"]).sum()), "lost": int(g["result"].isin(["lost", "half lost"]).sum()),
            "profit": float(g["profit"].sum()), "avg_win": float(g.loc[g["result"] == "won", "profit"].mean()),
            "since": pd.to_datetime(L["flagged_at"], utc=True).min().tz_convert("America/New_York")}


def example(L: pd.DataFrame) -> dict | None:
    """The bet the homepage explains in words: always the latest settled "team to win" bet, won or lost, so it's
    never a hand-picked winner."""
    if not len(L):
        return None
    g = L[L["result"].isin(["won", "lost"]) & (L["kind"] == "result") & L["outcome"].isin(["h", "a"])]
    g = g.dropna(subset=["home", "away", "sites", "n_sites", "chance", "odds", "edge", "kickoff"])
    if not len(g):
        return None
    ko = pd.to_datetime(g["kickoff"], utc=True)
    r = g.loc[ko.idxmax()]
    home = r["outcome"] == "h"
    return {"team": r["home"] if home else r["away"], "other": r["away"] if home else r["home"],
            "date": ko.max().tz_convert("America/New_York"), "site": str(r["sites"]).split(",")[0].strip(),
            "n_sites": int(r["n_sites"]), "chance": float(r["chance"]), "odds": float(r["odds"]),
            "edge": float(r["edge"]), "won": r["result"] == "won"}
