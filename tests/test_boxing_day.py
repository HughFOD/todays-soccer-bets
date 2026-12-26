import json

import pandas as pd
import pytest

from markets import extras, pinnacle

RUN = pd.Timestamp("2026-12-25 10:17", tz="UTC")      # 5:17 AM in New York on Christmas Day


def _raw(*kos, sport="soccer_epl"):
    return {f"{sport}|us": [{"id": str(i), "commence_time": k} for i, k in enumerate(kos)]}


def test_on_time_run_reaches_tomorrows_early_games_only():
    raw = _raw("2026-12-25T20:00:00Z", "2026-12-26T12:30:00Z", "2026-12-26T15:00:00Z", "2026-12-26T20:00:00Z")
    assert [i for _, i in extras.due(raw, RUN)] == ["0"]
    assert [i for _, i in extras.due_early(raw, RUN)] == ["1", "2"]          # not the 3 PM game
    late = pd.Timestamp("2026-12-25 23:00", tz="UTC")                        # a very late run: 24 hours covers them
    assert [i for _, i in extras.due(raw, late)] == ["1", "2", "3"]
    assert extras.due_early(raw, late) == []


def test_early_games_use_at_most_half_and_come_last(monkeypatch):
    calls, left = [], [1000.0]

    def get(url, **kw):
        calls.append(url.split("/events/")[1].split("/")[0])
        left[0] -= 30
        return json.dumps(_event()).encode(), {"x-requests-remaining": str(left[0])}
    monkeypatch.setattr(extras, "get", get)
    monkeypatch.setattr(extras, "budget", lambda *a, **k: 240.0)
    monkeypatch.delenv("GITHUB_EVENT_NAME", raising=False)
    for n_today, want_early in ((0, 4), (2, 4), (6, 2), (8, 0)):
        calls.clear(); left[0] = 1000.0
        monkeypatch.setattr(extras, "due", lambda raw, now=None, hours=24, n=n_today: [("soccer_italy_serie_a", f"t{i}") for i in range(n)])
        monkeypatch.setattr(extras, "due_early", lambda raw, now=None: [("soccer_epl", f"e{i}") for i in range(9)])
        _, _, info = extras.download("k", {}, 1000)
        assert calls == [f"t{i}" for i in range(n_today)] + [f"e{i}" for i in range(want_early)]
        assert info["extras_used"] <= 240


def _event(**kw):
    return {"id": "x", "commence_time": "2026-12-26T15:00:00Z", "home_team": "A", "away_team": "B",
            "bookmakers": [{"key": "pinnacle", "markets": [{"key": "h2h", "outcomes": [
                {"name": "A", "price": 2.0}, {"name": "Draw", "price": 3.5}, {"name": "B", "price": 4.0}]}]}], **kw}


def test_pinnacle_is_saved_apart_and_appends(monkeypatch, tmp_path):
    monkeypatch.delenv("GITHUB_EVENT_NAME", raising=False)
    monkeypatch.setattr("markets.usbooks.get", lambda url, **kw: (json.dumps([_event()]).encode(), {"x-requests-remaining": "99"}))
    raw, p = {"soccer_epl|us": [{"id": "x"}], "soccer_fa_cup|us": []}, tmp_path / "p.csv"
    before = json.dumps(raw)
    for day in (0, 1):
        assert pinnacle.collect("k", raw, "100", RUN + pd.Timedelta(hours=day), p) == "99"
    d = pd.read_csv(p)
    assert len(d) == 2 and list(d.columns) == pinnacle.COLS
    assert json.dumps(raw) == before                                         # the odds used for picks are untouched


@pytest.mark.parametrize("body", [b"not json", b"null", b'{"message": "x"}', b"[null, 3, {}]",
                                  json.dumps([_event(bookmakers=[])]).encode(), json.dumps([_event(commence_time="?")]).encode()])
def test_bad_pinnacle_replies_change_nothing(monkeypatch, tmp_path, body):
    monkeypatch.delenv("GITHUB_EVENT_NAME", raising=False)
    monkeypatch.setattr("markets.usbooks.get", lambda url, **kw: (body, {}))
    assert pinnacle.collect("k", {"soccer_epl|us": [{"id": "x"}]}, "100", RUN, tmp_path / "p.csv") == "100"
    assert not (tmp_path / "p.csv").exists()


def test_pinnacle_gives_up_quickly_when_down(monkeypatch, tmp_path):
    monkeypatch.delenv("GITHUB_EVENT_NAME", raising=False)
    calls = []

    def down(url, **kw):
        calls.append(url); raise TimeoutError
    monkeypatch.setattr("markets.usbooks.get", down)
    raw = {f"{s}|us": [{"id": "x"}] for s in ("soccer_epl", "soccer_efl_champ", "soccer_fa_cup", "soccer_italy_serie_a")}
    assert pinnacle.collect("k", raw, "100", RUN, tmp_path / "p.csv") == "100"
    assert len(calls) == pinnacle.MAX_FAILURES
