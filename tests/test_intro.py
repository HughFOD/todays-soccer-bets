import pandas as pd

from markets import site, track


def _bet(ko, result, profit, bet_outcome="h", kind="result", odds=1.4, chance=0.72):
    return {"key": ko, "flagged_at": "2026-11-01T10:00:00+00:00", "kickoff": ko, "home": "A & Co", "away": "B", "bet": "x",
            "kind": kind, "outcome": bet_outcome, "sites": "BetMGM, Caesars", "n_sites": 5, "odds": odds, "chance": chance,
            "edge": chance * odds - 1, "result": result, "profit": profit}


def test_record_shows_money_beside_the_wins():
    L = pd.DataFrame([_bet("2026-11-02T15:00:00Z", "won", 40.0), _bet("2026-11-03T15:00:00Z", "lost", -1100.4),
                      _bet("2026-11-04T15:00:00Z", "push", 0.0), _bet("2026-11-09T15:00:00Z", "", float("nan"))])
    h = site.score_html(track.headline(L))
    assert "1\u20131" in h and "\u2212$1,060" in h and "money lost" in h and h.count("<span class=\"v neg\"") == 1
    up = site.score_html(track.headline(L.head(1)))
    assert "+$40" in up and "money won" in up


def test_example_is_the_latest_settled_win_bet_won_or_lost():
    L = pd.DataFrame([_bet("2026-11-02T15:00:00Z", "won", 40.0), _bet("2026-11-05T15:00:00Z", "lost", -100.0, "a", chance=0.86, odds=1.2),
                      _bet("2026-11-06T15:00:00Z", "won", 40.0, "d"), _bet("2026-11-07T15:00:00Z", "won", 40.0, kind="totals")])
    h = site.example_html(track.example(L))
    assert "B to beat A &amp; Co on Nov 5" in h and "didn\u2019t win, so that bet lost $100" in h
    assert "an 86% chance" in h and "an 83% chance" in h and "would win $20" in h and "about $3.20 more" in h


def test_intro_is_left_out_before_any_result():
    empty = pd.DataFrame(columns=track.COLS)
    assert site.score_html(track.headline(empty)) == "" == site.example_html(track.example(empty))
