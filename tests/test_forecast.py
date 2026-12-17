"""The research layer must never turn a hindsight result into a price or entry."""

import copy
import json
import math

import pytest

from ufc_mentions.forecast import enrich_forecasts


def sample(day, yes, n=6, phrase="Choke / Choked", available=None):
    return {"date": day, "available_at": available or day + "T23:00:00Z",
            "yes": yes, "n": n, "phrase": phrase}


def history():
    return [sample("2026-01-01", 1), sample("2026-01-08", 3),
            sample("2026-01-08", 12, 12, "Choke")]


def payload(**overrides):
    now = "2026-01-13T12:00:00Z"
    row = {"ticker": "A", "event_date": "2026-01-15", "phrase": "CHOKE/Choked",
           "quote_timestamp": now, "market_status": "active",
           "yes_bid": .45, "yes_ask": .55, "paper_eligible": False, "watch": False}
    return {"generated_at": now, "kalshi": [{**row, **overrides}]}


def test_history_only_shrinks_to_prior_rate_without_mutating_entry_or_signals():
    data = payload(probability_source="history", model_probability=.999)
    original = copy.deepcopy(data["kalshi"][0])
    row = enrich_forecasts(data, history())["kalshi"][0]
    forecast = row.pop("research")
    assert row == original
    assert forecast["source"] == "history"
    assert (forecast["n"], forecast["yes"], forecast["cards"]) == (12, 4, 2)
    assert forecast["probability"] == pytest.approx((4 + 10 * 16 / 24) / 22)
    assert forecast["market_weight"] == pytest.approx(.5 * .9**2)
    assert forecast["consensus"] == pytest.approx(.5 * .405 + forecast["probability"] * .595)


def test_new_or_rare_phrases_and_matching_substrings_do_not_get_fallback():
    for name in ("Choke", "Choke / Choked / Chokehold", "", "New", "Choke /"):
        assert "research" not in enrich_forecasts(payload(phrase=name), history())["kalshi"][0]
    # Repeated feed records on one date cannot unlock fallback.
    a = sample("2026-01-01", 7, 15)
    assert "research" not in enrich_forecasts(payload(), [a, a])["kalshi"][0]
    small = [sample("2026-01-01", 3, 5), sample("2026-01-08", 3, 6)]
    assert "research" not in enrich_forecasts(payload(), small)["kalshi"][0]


def test_stale_missing_future_and_crossed_quotes_suppress_only_consensus():
    for override in ({"yes_bid": None}, {"yes_bid": .9}, {"yes_ask": math.nan},
                     {"quote_timestamp": "2026-01-13T11:57:59Z"},
                     {"quote_timestamp": "2026-01-13T12:00:01Z"}):
        data = payload(probability_source="fight_context_model", model_probability=.2, **override)
        result = enrich_forecasts(data, history())["kalshi"][0]["research"]
        assert result["source"] == "blend"
        assert result["probability"] == pytest.approx((.2 * 40 + 4) / 52)
        assert result["consensus"] is result["market_weight"] is None
    narrow = enrich_forecasts(payload(), history())["kalshi"][0]["research"]
    wide = enrich_forecasts(payload(yes_ask=.85), history())["kalshi"][0]["research"]
    assert wide["market_weight"] < narrow["market_weight"]


def test_history_cannot_overwhelm_the_fight_prediction():
    data = payload(probability_source="fight_context_model", model_probability=.1)
    result = enrich_forecasts(data, [sample("2026-01-01", 5000, 5000)])["kalshi"][0]["research"]
    assert result["probability"] == pytest.approx(.4)
    result = enrich_forecasts(data, [])["kalshi"][0]["research"]
    assert result["source"] == "original" and result["probability"] == .1


def test_undated_future_and_late_settlements_never_leak():
    for day, available in [("2026-01-08", "2026-01-13T13:00:00Z"),
                           ("2026-01-08", "2026-01-11T13:00:00"),
                           ("2026-01-08", "invalid"),
                           ("2026-01-15", "2026-01-10T13:00:00Z")]:
        obs = [history()[0], sample(day, 3, available=available)]
        assert "research" not in enrich_forecasts(payload(), obs)["kalshi"][0]


def test_finished_or_uncertain_event_removes_old_forecast():
    for override in ({"market_status": "closed"}, {"market_result": "no"},
                     {"entry_deadline": "2026-01-13T12:00:00Z"},
                     {"event_date": "2026-01-13"}, {"event_date": ""}):
        data = payload(research={"probability": .5}, **override)
        assert "research" not in enrich_forecasts(data, history())["kalshi"][0]
    data = payload(event_date="2026-01-13")
    data["kalshi_cards"] = [{"event_date": "2026-01-13", "entry_deadline": "2026-01-13T15:00:00Z"}]
    assert "research" in enrich_forecasts(data, history())["kalshi"][0]


def replay():
    market = {"ticker": "T1", "phrase": "Choke / Choked", "result": "yes",
              "ask": [.4, .99, .5], "bid": [.2, .98, .3], "model": [.2, .99, .1]}
    return {"event_date": "2026-01-15",
            "entry_deadline": "2026-01-15T18:00:00Z", "entry_deadline_source": "https://www.ufc.com/events",
            "stamps": ["2026-01-15T07:00:00-05:00", "2026-01-15T12:00:01Z", "2026-01-15T11:00:00Z"],
            "markets": [market, {**market, "ticker": "T2", "bid": [None, .2, .2]},
                        {**market, "ticker": "T3", "result": None}]}


def test_paired_replay_uses_last_at_noon_utc_and_only_settlements_available_then():
    data = {"tapes": [replay()]}
    observations = history() + [sample("2026-01-11", 5, available="2026-01-15T12:00:01Z")]
    report = enrich_forecasts(data, observations)["forecast_report"]
    row = report["overall"]
    assert row["eligible"] == 2 and row["n"] == 1
    p = (.2 * 40 + 4) / 52
    for key, value in (("original", .2), ("blend", p), ("market", .3),
                       ("consensus", p + .5 * .8**2 * (.3 - p))):
        assert row[key]["log_loss"] == pytest.approx(-math.log(value))
        assert row[key]["brier"] == pytest.approx((1 - value)**2)
    assert report["cards"][0]["snapshot"] == "2026-01-15T12:00:00+00:00"
    data["tapes"][0]["entry_deadline"] = "2026-01-15T12:00:00Z"
    report = enrich_forecasts(data, observations)["forecast_report"]
    assert report["overall"]["n"] == 2
    assert report["overall"]["original"]["log_loss"] == pytest.approx(-math.log(.1))
    data["tapes"][0]["stamps"] = ["2026-01-15T14:00:00Z", "invalid", "2026-01-15T10:00:00"]
    report = enrich_forecasts(data, observations)["forecast_report"]
    assert report["overall"]["n"] == 0 and report["overall"]["market"]["brier"] is None


def test_fallback_evaluation_scores_each_outcome_on_the_same_subset():
    # Only the third date has two earlier dates with 12 matching observations.
    obs = history() + [sample("2026-01-15", 2, 8), sample("2026-01-15", 1, 1, "New")]
    report = enrich_forecasts({}, obs)["forecast_report"]["fallback"]
    assert report["eligible"] == 33 and report["n"] == 8 and report["cards"] == 1
    for key, p in (("base", 16 / 24), ("history", (4 + 10 * 16 / 24) / 22)):
        assert report[key]["log_loss"] == pytest.approx(-(2 * math.log(p) + 6 * math.log(1 - p)) / 8)
        assert report[key]["brier"] == pytest.approx((2 * (1 - p)**2 + 6 * p**2) / 8)


def test_exchange_history_precedes_tapes_and_repeated_publish_is_idempotent():
    data = payload(event_date="2026-01-25")
    data["generated_at"] = "2026-01-22T00:00:00Z"
    data["tapes"] = [replay(), replay()]
    observations = history() + [sample("2026-01-15", 0, 5)]
    enrich_forecasts(data, observations)
    assert data["kalshi"][0]["research"]["n"] == 17
    assert data["kalshi"][0]["research"]["yes"] == 4
    first = json.dumps(data, allow_nan=False)
    enrich_forecasts(data, observations)
    assert first == json.dumps(data, allow_nan=False)


def test_replay_predictions_join_by_ticker_and_exclude_unqualified_fights():
    tape = replay()
    tape["markets"][0]["event_ticker"] = "E"
    unqualified = {"tapes": [tape], "settlement_history": {
        "cards": {"2026-01-01": {"counts": {"Choke / Choked": [2, 4]}, "available_at": "2026-01-02T00:00:00Z"}},
        "excluded_events": ["E"],
    }}
    report = enrich_forecasts(unqualified)["forecast_report"]
    assert not report["predictions"]
    assert report["overall"]["n"] == 0
    unqualified["settlement_history"]["excluded_events"] = []
    report = enrich_forecasts(unqualified)["forecast_report"]
    assert set(report["predictions"]) == {"T1"}
    prediction = report["predictions"]["T1"]
    assert prediction["n"] == 4 and prediction["cards"] == 1 and prediction["yes"] == 2
    assert prediction["probability"] == pytest.approx(10 / 44, abs=1e-6)
    assert prediction["consensus"] == pytest.approx(10 / 44 + (.3 - 10 / 44) * .32, abs=1e-6)


def test_cloud_clock_and_rule_disagreement():
    data = payload(rules_primary="Announcer says choke / choked as part of the broadcast.")
    result = enrich_forecasts(data, history(), as_of="2026-01-13T12:05:00Z")
    assert result["kalshi"][0]["research"]["consensus"] is None
    data["kalshi"][0]["rules_primary"] = "Announcer says Choke as part of the broadcast."
    assert "research" not in enrich_forecasts(data, history())["kalshi"][0]


def test_additional_replay_dates_need_a_verified_start():
    for override in ({"entry_deadline": None}, {"entry_deadline_source": "https://ufc.com.example.com/"},
                     {"entry_deadline": "2026-01-15T18:00:00"}):
        data = {"tapes": [{**replay(), **override}]}
        result = enrich_forecasts(data, history())["forecast_report"]
        assert result["overall"]["n"] == 0 and result["predictions"] == {}


def test_local_build_contains_the_same_exclusions_and_history_as_cloud():
    from ufc_mentions.settlement_history import excluded_events, load_history

    data = enrich_forecasts({})
    assert frozenset(data["settlement_history"]["excluded_events"]) == excluded_events()
    assert data["forecast_report"]["fallback"]["eligible"] == sum(row["n"] for row in load_history())
