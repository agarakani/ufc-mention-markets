import json
from datetime import datetime, timezone
from types import SimpleNamespace

import pandas as pd
import pytest

from scripts.live import cloud_model, cloud_refresh
from scripts.live.cloud_model import SOURCE, apply_cloud_model
from scripts.live.cloud_refresh import repriced_payload
from scripts.model.export_cloud_model import build_snapshot
from ufc_mentions.kalshi_client import TopOfBook
from ufc_mentions.kalshi_context_model import KalshiFightContextModel
from ufc_mentions.kalshi_mentions import TranscriptCorpus, TranscriptFight

NOW = datetime(2026, 12, 1, tzinfo=timezone.utc)
FORMS = ("Blood", "Bloody")


def market(**kwargs):
    return dict({
        "ticker": "KXFIGHTMENTION-27MAR21TEST-BLOOD",
        "event_date": "2027-03-21",
        "fighter_1": "Álice", "fighter_2": "Bruno",
        "phrase": "Blood / Bloody",
        "rules_primary": "If a commentator says Blood / Bloody as part of the fight, resolves YES.",
        "model_probability": None,
    }, **kwargs)


@pytest.fixture(scope="module")
def fitted(tmp_path_factory):
    fights, rows = [], []
    for i, day in enumerate(pd.date_range("2024-01-01", periods=60, freq="7D")):
        event = day.date().isoformat()
        a, b = ("Alice", "Bruno", "Carla")[i % 3], ("David", "Emily")[i % 2]
        text = "private transcript" if i % 5 < 3 else "bloody"
        fights.append(TranscriptFight(str(i), event, a, b, "", "", text))
        rows.append({"transcript_id": str(i), "event_date": event, "fighter_1": a, "fighter_2": b,
                     "weight_class": "Heavyweight" if i % 2 else "Flyweight",
                     "kaggle_R_wins": i % 9, "event_title": "UFC 300" if i % 2 else "UFC Fight Night"})
    model = KalshiFightContextModel(
        pd.DataFrame(rows), TranscriptCorpus(fights), min_training_rows=10,
        calibration={"a": 1.3, "b": -.15}, group_bias={"blood|bloody": .3}, feature_set="v2",
    )
    data = build_snapshot(model, [{"forms": FORMS}], NOW)
    path = tmp_path_factory.mktemp("snapshot") / "model.json"
    path.write_text(json.dumps(data, allow_nan=False))
    return model, path


@pytest.mark.parametrize("left,right,event", [
    ("Álice", "Bruno", "2027-03-21"), ("Emily", "Carla", "2026-12-25"),
    ("Bruno", "David", "2027-08-12"),
])
def test_portable_predictions_match_local_model(fitted, left, right, event):
    model, path = fitted
    assert "private transcript" not in path.read_text()
    row = market(fighter_1=left, fighter_2=right, event_date=event)
    payload = {"kalshi": [row]}
    apply_cloud_model(payload, NOW.isoformat(), path)
    reference = model.predict(FORMS, left, right, event)
    assert reference.status == "ok"
    assert row["model_probability"] == pytest.approx(reference.probability, abs=1e-9)
    assert row["context_row_source"] == SOURCE
    assert not row["paper_eligible"] and not row["trust_ok"]
    repriced_payload(payload, lambda _: TopOfBook(.40, .41, .59, .60), NOW.isoformat())
    assert not row["watch"]


def test_local_forecasts_win_and_stale_cloud_forecasts_are_invalidated(fitted, tmp_path):
    _, path = fitted
    local = market(model_probability=.17, probability_source="fight_context_model")
    cloud = market()
    board = {"kalshi": [local, cloud]}
    apply_cloud_model(board, NOW.isoformat(), path)
    assert local == market(model_probability=.17, probability_source="fight_context_model")
    assert cloud["model_probability"] is not None
    apply_cloud_model(board, NOW.isoformat(), tmp_path / "missing")
    assert cloud["model_probability"] is None
    assert cloud["context_probability"] is None
    assert not cloud["watch"]


@pytest.mark.parametrize("changes", [
    {"fighter_1": "New Fighter"}, {"fighter_1": "Bruno"}, {"event_date": "2024-01-01"},
    {"rules_primary": "No rules"}, {"phrase": "Blood"},
    {"phrase": "Choke", "rules_primary": "If he says Choke as part of the fight"},
])
def test_unmatched_rows_stay_unscored(fitted, changes):
    _, path = fitted
    row = market(**changes)
    apply_cloud_model({"kalshi": [row]}, NOW.isoformat(), path)
    assert row["model_probability"] is None


def test_bad_artifact_or_future_snapshot_never_produces_predictions(fitted, tmp_path):
    _, path = fitted
    row = market()
    apply_cloud_model({"kalshi": [row]}, "2026-11-01T00:00:00+00:00", path)
    assert row["model_probability"] is None
    damaged = tmp_path / "bad.json"
    damaged.write_text("{")
    apply_cloud_model({"kalshi": [row]}, NOW.isoformat(), damaged)
    assert row["model_probability"] is None


def test_catalog_discovery_scores_matching_new_listing(fitted, monkeypatch):
    _, path = fitted
    monkeypatch.setattr(cloud_model, "SNAPSHOT", path)
    monkeypatch.setattr(cloud_refresh, "fetch_schedule", lambda: {"events": [
        {"date": "2027-03-21", "name": "UFC 999", "source_url": "https://example.test"}
    ]})
    event = {"event_ticker": "KXFIGHTMENTION-27MAR21TEST", "series_ticker": "KXFIGHTMENTION",
             "title": "What will announcers say during Alice vs Bruno UFC Fight?"}
    row = market()
    listing = {"ticker": row["ticker"], "status": "active",
               "custom_strike": {"Word": row["phrase"]}, "rules_primary": row["rules_primary"]}
    client = SimpleNamespace(scan_events=lambda **kwargs: [event], get_markets=lambda **kwargs: [listing])
    board = cloud_refresh.refresh_catalog({}, client, NOW.isoformat())
    assert board["kalshi"][0]["context_row_source"] == SOURCE
    assert board["kalshi_cards"][0]["model_ready_count"] == 1
    assert board["kalshi_cards"][0]["watch_count"] == 0
