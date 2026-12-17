"""Read-only inference for the fitted model's names-and-history branch.

No training libraries or executable model files are needed on the scheduled
runner. A local full-stat prediction always takes precedence.
"""

from __future__ import annotations

import json
import math
from datetime import date, datetime
from pathlib import Path

from ufc_mentions.entry_rules import normalize_forms
from ufc_mentions.kalshi_mentions import normalized_name, phrase_forms_from_rules

SNAPSHOT = Path(__file__).resolve().parents[2] / "model" / "cloud_snapshot.json"
SOURCE = "cloud_names_history"


def group_key(forms: tuple[str, ...]) -> str:
    if any("|" in form for form in forms):
        raise ValueError("Unsupported compound rule")
    return "|".join(sorted(normalize_forms(forms)))


def _sigmoid(z: float) -> float:
    if not math.isfinite(z):
        raise ValueError("Non-finite logit")
    t = math.exp(-abs(z))
    return (1 if z >= 0 else t) / (1 + t)


def _logit(p: float) -> float:
    p = min(1 - 1e-6, max(1e-6, p))
    return math.log(p / (1 - p))


def predict(group: dict, left: str, right: str, event: date) -> float:
    """Evaluate the eight varying features of _minimal_future_frame."""
    names = normalized_name(left), normalized_name(right)
    if not all(names) or names[0] == names[1]:
        raise ValueError("Missing or duplicate fighter")
    (a, n), (b, m) = (group["fighters"][name] for name in names)
    if not (0 <= a <= 1 and 0 <= b <= 1 and n > 0 and m > 0):
        raise ValueError("Invalid fighter prior")

    # Order matches the local feature_names() and date features. Both names
    # must have history, so both_seen is always one.
    values = (event.year - 2000, event.month, (event.month + 2) // 3,
              (a + b) / 2, max(a, b), max(n, m), 1, abs(a - b))
    z = group["intercept"] + math.fsum(
        w * x for w, x in zip(group["weights"], values, strict=True)
    )
    p = _sigmoid(z)
    if group["platt"] is not None:
        slope, intercept = group["platt"]
        p = _sigmoid(slope * _logit(p) + intercept)
        if abs(slope) > 5:
            p = .5 + .5 * (p - .5) / abs(slope)
    if group["calibration"]:
        p = _sigmoid(group["calibration"]["a"] * _logit(p) + group["calibration"]["b"])
    if group["bias"]:
        p = _sigmoid(_logit(p) + group["bias"])
    return p


def apply_cloud_model(payload: dict, now_iso: str, path: Path | None = None) -> None:
    """Score new listings and invalidate cached cloud scores on each refresh."""
    path = path or SNAPSHOT
    rows = []
    for row in payload.get("kalshi") or []:
        if row.get("context_row_source") == SOURCE:
            row.update(model_probability=None, probability_source="unavailable", status="unavailable",
                       context_probability=None, context_status="unavailable", context_row_source="",
                       context_note="No matching cloud forecast.", watch=False, paper_eligible=False)
            row.pop("cloud_model_at", None)
        if row.get("model_probability") is None:
            rows.append(row)
    if not rows or not path.is_file():
        return
    try:
        snapshot = json.loads(path.read_text(encoding="utf-8"))
        built = datetime.fromisoformat(snapshot["built_at"])
        cutoff = date.fromisoformat(snapshot["history_through"])
        if snapshot["version"] != 1 or built > datetime.fromisoformat(now_iso) or cutoff > built.date():
            raise ValueError("Invalid model version or date")
    except (OSError, KeyError, TypeError, ValueError) as exc:
        print(f"Cloud model unavailable: {exc}")
        return

    for row in rows:
        try:
            event = date.fromisoformat(row["event_date"])
            if event <= cutoff or event < built.date():
                continue
            forms = phrase_forms_from_rules(dict(row, yes_sub_title=row["phrase"]))
            group = snapshot["groups"][group_key(forms)]
            p = predict(group, row["fighter_1"], row["fighter_2"], event)
        except (ValueError, KeyError, TypeError, OverflowError):
            # Unknown fighters/rules, unsupported feature sets and damaged
            # records are unscored. They can still show market prices.
            continue
        row.update(
            model_probability=p, probability_source="fight_context_model", status="ok",
            cloud_model_at=snapshot["built_at"], context_status="ok", context_row_source=SOURCE,
            context_probability=p, forms=" | ".join(forms),
            context_note="Fitted model using fighter mention history and date only. No matchup stats. Display only.",
            trust_ok=False, trust_note="Cloud forecasts are display only.", watch=False,
            paper_eligible=False, data_risk=True, data_buffer=0.10, fee_buffer=0.02,
        )
