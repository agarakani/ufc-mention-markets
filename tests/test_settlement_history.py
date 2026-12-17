from copy import deepcopy

import pytest

from ufc_mentions import settlement_history as history

DAY = "2026-07-25"
EVENT = "KXFIGHTMENTION-26JUL25ONE"
STAMP = "2026-07-26T08:00:00+00:00"


def event(ticker=EVENT, url="https://ufc.com"):
    return {"series_ticker": "KXFIGHTMENTION", "event_ticker": ticker, "settlement_sources": [{"url": url}]}


def market(ticker=EVENT, word="Blood / Bloody", result="yes", **fields):
    return {
        "ticker": ticker + "-" + word, "event_ticker": ticker,
        "yes_sub_title": word, "rules_primary": f"If a commentator says {word} as part of a fight.",
        "result": result, "status": "finalized", "settlement_ts": STAMP, **fields,
    }


def test_qualification_and_provenance_are_checked_before_counting():
    two, other = EVENT + "2", EVENT + "3"
    events = [event(), event(two), event(other, "https://ufc.com.invalid")]
    markets = [market(), market(), market(word="Event does not qualify", result="no"),
               market(two, result="no"), market(two, word="Event does not qualify"), market(other)]
    snapshot = history.aggregate(events, markets)
    assert snapshot["excluded_events"] == [two]
    assert snapshot["cards"][DAY]["fights"] == 1
    assert snapshot["cards"][DAY]["counts"] == {"Blood / Bloody": [1, 1]}
    assert history.excluded_events({"settlement_history": snapshot}) == {two}


def test_latest_settlement_time_on_card_and_exact_variants_survive_grouping():
    other = EVENT + "2"
    snapshot = history.aggregate([event(), event(other)], [
        market(word="Blood"), market(), market(other, result="no", settlement_ts="2026-07-26T05:00:01-04:00"),
    ])
    rows = history.load_history({"settlement_history": snapshot})
    assert {(r["phrase"], r["yes"], r["n"]) for r in rows} == {("Blood", 1, 1), ("Blood / Bloody", 1, 2)}
    assert {r["available_at"] for r in rows} == {"2026-07-26T09:00:01.000000+00:00"}


def test_bad_outcomes_timestamps_and_wording_are_excluded():
    for row in [market(settlement_ts=""), market(settlement_ts=DAY), market(status="active"),
                market(result="void"), market(rules_primary="If a commentator says Dana as part of a fight.")]:
        assert history.aggregate([event()], [row])["cards"] == {}
    pending = market(word="Event does not qualify", status="closed", result="")
    assert history.aggregate([event()], [market(), pending])["cards"] == {}
    with pytest.raises(ValueError, match="Conflicting"):
        history.aggregate([event()], [market(), market(result="no")])


class Client:
    def __init__(self):
        self.calls = []

    def get(self, path, params):
        self.calls.append(path)
        assert params["series_ticker"] == "KXFIGHTMENTION"
        if path.endswith("/events"):
            return {"events": [event()]}
        if path.endswith("/historical/markets") and not params["cursor"]:
            return {"markets": [market(word="Choke")], "cursor": "next"}
        return {"markets": [market()]}


def test_daily_refresh_adds_pages_and_deduplicates_archive_overlap(monkeypatch):
    client = Client()
    first = history.aggregate([event()], [market()])
    payload = {"settlement_history": first}
    history.refresh_history(payload, client, STAMP)
    assert len(client.calls) == 4
    assert {r["phrase"]: r["n"] for r in history.load_history(payload)} == {"Choke": 1, "Blood / Bloody": 1}
    history.refresh_history(payload, client, "2026-07-26T23:59:59Z")
    assert len(client.calls) == 4
    before = deepcopy(payload)
    monkeypatch.setattr(history, "download_history", lambda _: first)
    history.refresh_history(payload, client, "2026-07-28T00:00:00Z")
    assert payload == before


def test_broken_pagination_keeps_previous_history():
    class BrokenClient:
        def get(self, path, params):
            return {"events": [event()], "cursor": "stuck"}

    with pytest.raises(ValueError, match="Repeated cursor"):
        history.download_history(BrokenClient())
    payload = {}
    history.refresh_history(payload, BrokenClient(), STAMP)
    assert not payload
    assert history.load_history() == history.load_history(payload)


def test_packaged_counts_are_usable_without_download():
    rows = history.load_history()
    assert len({r["date"] for r in rows}) >= 21
    assert sum(r["n"] for r in rows) >= 1250
    assert all(0 <= r["yes"] <= r["n"] and r["phrase"] != "Event does not qualify" for r in rows)
    assert {"KXFIGHTMENTION-26JUL18HOLSMI", "KXFIGHTMENTION-26JUL25DULTUR"} <= history.excluded_events()
