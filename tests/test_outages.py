import copy
import io
import json
import urllib.error

import pytest

from markets import extras, track, usbooks


def _event(i="x"):
    out = lambda a, b: [{"name": "Over", "point": 9.5, "price": a}, {"name": "Under", "point": 9.5, "price": b}]
    return {"id": i, "commence_time": "2030-01-05T15:00:00Z", "home_team": "A", "away_team": "B", "bookmakers": [
        {"key": s, "markets": [{"key": "alternate_totals_corners", "outcomes": out(1.9 + k / 50, 1.9)}]}
        for k, s in enumerate(("fanduel", "draftkings", "betmgm"))]}


def _http(code):
    return urllib.error.HTTPError("u", code, "x", {}, io.BytesIO())


def test_clean_leaves_a_good_event_alone():
    assert usbooks.clean(copy.deepcopy(_event())) == _event()


@pytest.mark.parametrize("bad", [{"name": "Over", "point": 9.5}, {"name": "Over", "point": 9.5, "price": None},
                                 {"name": "Over", "point": 9.5, "price": "n/a"}, {"point": 9.5, "price": 2.0},
                                 {"name": "Over", "point": "x", "price": 2.0}, {"name": "Over", "price": float("nan")}, None, 7])
def test_a_bad_price_drops_only_that_price(bad):
    ev = _event()
    ev["bookmakers"][0]["markets"][0]["outcomes"][0] = bad
    t = extras.price(extras.table({"x": usbooks.clean(ev)}, usbooks.SITES))
    assert len(t) == 5 and (t["edge"].notna()).sum() == 4                    # the two complete sites are still priced


@pytest.mark.parametrize("ev", [None, [], "x", {}, {"message": "error"}, {**_event(), "commence_time": "soon"},
                                {**_event(), "home_team": None}])
def test_unusable_events_are_dropped(ev):
    assert usbooks.clean(ev) is None


def test_outage_counts_only_unanswered_requests_in_a_row():
    o = usbooks.Outage(3)
    assert [o.failed(TimeoutError()), o.failed(_http(503))] == [False, False]
    assert not o.failed(_http(422))                                          # out of season: an answer
    assert [o.failed(TimeoutError()), o.failed(ConnectionResetError()), o.failed(urllib.error.URLError("x"))] == [False, False, True]


@pytest.fixture
def games(monkeypatch):
    monkeypatch.delenv("GITHUB_EVENT_NAME", raising=False)
    monkeypatch.setattr(extras, "budget", lambda *a, **k: 900.0)
    monkeypatch.setattr(extras, "due", lambda *a, **k: [("soccer_epl", f"g{i}") for i in range(20)])
    monkeypatch.setattr(extras, "due_early", lambda *a, **k: [])


def test_extras_stop_when_the_service_hangs_and_keep_what_arrived(monkeypatch, games):
    calls = []

    def get(url, **kw):
        calls.append(url)
        if len(calls) > 4:
            raise TimeoutError
        return json.dumps(_event()).encode(), {"x-requests-remaining": str(5000 - 30 * len(calls))}
    monkeypatch.setattr(extras, "get", get)
    out, left, info = extras.download("k", {}, 5000)
    assert len(out) == 4 and len(calls) == 7 and left == 4880 and info["extras_used"] == 120


def test_extras_stop_when_the_service_is_slow(monkeypatch, games):
    clock = iter(range(0, 10_000, 100))
    monkeypatch.setattr(extras.time, "monotonic", lambda: next(clock))
    monkeypatch.setattr(extras, "get", lambda url, **kw: (json.dumps(_event()).encode(), {"x-requests-remaining": "5000"}))
    assert len(extras.download("k", {}, 5000)[0]) == 4


def test_extras_stay_within_budget_without_a_credit_count(monkeypatch, games):
    monkeypatch.setattr(extras, "get", lambda url, **kw: (json.dumps(_event()).encode(), {}))
    monkeypatch.setattr(extras, "budget", lambda *a, **k: 150.0)
    out, left, info = extras.download("k", {}, 5000)
    assert len(out) == 5 and info["extras_used"] == 150 and left == 4850


def test_a_dead_service_ends_the_run_early_without_saving(monkeypatch, tmp_path):
    calls = []

    def fetch(*a, **k):
        calls.append(a)
        raise TimeoutError
    monkeypatch.setattr(usbooks, "fetch", fetch)
    with pytest.raises(SystemExit):
        usbooks.download("k", tmp_path / "o.json")
    assert len(calls) == 3 and not (tmp_path / "o.json").exists()


def test_scores_stop_when_the_service_hangs(monkeypatch):
    calls = []

    def get(url):
        calls.append(url)
        raise TimeoutError
    monkeypatch.setattr(track, "_get", get)
    assert track.fetch_scores("k", list("abcdef")) == {} and len(calls) == 3
