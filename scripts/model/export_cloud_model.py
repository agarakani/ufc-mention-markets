"""Export the fitted model's names-only route as data, without any transcripts.

Run from the project root on the machine holding the training data:
    python3 -m scripts.model.export_cloud_model
"""

from __future__ import annotations

import argparse
import copy
import json
import math
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd

from scripts.live.cloud_model import SNAPSHOT, group_key, predict
from scripts.model.audit_grouped_rules import DATA_DEFAULT, load_rule_groups
from ufc_mentions.entry_rules import BACKTEST_GROUPS_CSV
from ufc_mentions.fighter_history_features import add_prior_fighter_features, feature_names, fighter_key
from ufc_mentions.kalshi_context_model import (
    HISTORY_DEFAULT, TARGET, KalshiFightContextModel, _prepare_with_types,
)
from ufc_mentions.kalshi_mentions import TranscriptCorpus
from ufc_mentions.train_baseline_models import fit_platt


def export_group(model: KalshiFightContextModel, forms: tuple[str, ...], check_date: date) -> dict:
    target = model._fit_target(forms)
    if target.prediction.status != "ok":
        raise ValueError(f"{forms}: {target.prediction.note}")
    history_cols = feature_names(TARGET)
    varying = ["event_year", "event_month", "event_quarter", *history_cols]
    if not set(varying).issubset(target.numeric_columns):
        raise ValueError("Unsupported feature layout. No snapshot was written.")

    # Median imputation, one-hot encoding and all fixed covariates are
    # absorbed into the intercept. The remaining pipeline is affine in
    # these eight numeric inputs. Probe it at the origin and unit vectors.
    base = model._minimal_future_frame("Left", "Right", "2000-01-01")
    probes = pd.concat([base] * (len(varying) + 1), ignore_index=True)
    inputs = np.vstack((np.zeros(len(varying)), np.eye(len(varying))))
    inputs[:, 0] += 2000
    probes[varying] = inputs
    x = _prepare_with_types(probes, target.columns, target.numeric_columns, target.categorical_columns)
    logits = target.pipeline.decision_function(x)

    # Pair each fighter with themselves to get the individual smoothed rate
    # and support from the real feature builder, once per phrase.
    names = sorted({fighter_key(v) for col in ("fighter_1", "fighter_2")
                    for v in target.history[col].dropna()} - {""})
    future = pd.DataFrame({"fighter_1": names, "fighter_2": names})
    _, prior = add_prior_fighter_features(target.history, [TARGET], future)
    fighters = {name: [float(rate), int(n)] for name, rate, n in
                zip(names, prior[history_cols[0]], prior[history_cols[2]], strict=True)}
    platt = fit_platt(target.y_validation, target.validation_probability)
    group = {
        "intercept": float(logits[0]), "weights": (logits[1:] - logits[0]).tolist(),
        "platt": None if platt is None else [float(platt.coef_[0][0]), float(platt.intercept_[0])],
        "calibration": model.calibration,
        "bias": (model.group_bias or {}).get(group_key(forms), 0),
        "fighters": fighters,
    }

    # Verify each export against the ordinary model without the optional
    # upcoming/master tables at prediction time. Retain the fitted targets.
    reference = copy.copy(model)
    reference.master = reference.upcoming = pd.DataFrame()
    reference._prediction_cache = {}
    left, right = names[0], names[-1]
    local = reference.predict(forms, left, right, check_date.isoformat())
    cloud = predict(group, left, right, check_date)
    if local.probability is None or not math.isclose(local.probability, cloud, abs_tol=1e-9, rel_tol=0):
        raise ValueError(f"{forms}: local and exported forecasts differ. No snapshot was written.")
    return group


def build_snapshot(model: KalshiFightContextModel, groups: list[dict], now: datetime) -> dict:
    dates = [model.history["event_date"]]
    if model.label_weight and not model.labels.empty:
        dates.append(model.labels["event_date"])
    observed = pd.to_datetime(pd.concat(dates), errors="coerce")
    if observed.isna().any() or observed.empty or observed.max().date() > now.date():
        raise ValueError("History contains missing, invalid or future dates.")
    snapshot = {"version": 1, "built_at": now.isoformat(timespec="seconds"),
                "history_through": observed.max().date().isoformat(), "groups": {}}
    for group in groups:
        forms = group["forms"]
        print(f"Fitting {' / '.join(forms)}", flush=True)
        snapshot["groups"][group_key(forms)] = export_group(model, forms, now.date() + timedelta(days=1))
    if not snapshot["groups"]:
        raise ValueError("No phrase groups to export.")
    return snapshot


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--groups", type=Path, default=BACKTEST_GROUPS_CSV,
                        help="CSV with exact forms or phrase column")
    parser.add_argument("--output", type=Path, default=SNAPSHOT)
    args = parser.parse_args()
    for path in (DATA_DEFAULT, HISTORY_DEFAULT, args.groups):
        if not path.exists():
            parser.error(f"Missing {path}. Run this on the machine with your training files.")
    groups = load_rule_groups(args.groups)
    model = KalshiFightContextModel.load(TranscriptCorpus.load(DATA_DEFAULT))
    snapshot = build_snapshot(model, groups, datetime.now(timezone.utc))
    data = json.dumps(snapshot, sort_keys=True, allow_nan=False, separators=(",", ":"))
    args.output.parent.mkdir(parents=True, exist_ok=True)
    temp = args.output.with_suffix(".json.tmp")
    temp.write_text(data + "\n", encoding="utf-8")
    temp.replace(args.output)
    print(f"Wrote {len(snapshot['groups'])} groups to {args.output}. Review before publishing.")


if __name__ == "__main__":
    main()
