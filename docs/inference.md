# Cloud forecasts

The scheduled refresh can score new Kalshi listings while the local collector
is offline. It needs a one-time export from the computer with the training
data. Without that export it still refreshes cards and prices, and leaves
unscored markets blank.

## Export on the training machine

After updating the project, activate the Python environment you use for the
local collector. From the repository root run

```bash
python3 -m scripts.model.export_cloud_model
```

The command uses `ufc_cleaned_export/`, `data/processed/joined_fights.csv`
and the exact phrase groups in `model_outputs/kalshi_context_model_backtest.csv`.
To change coverage, pass `--groups path/to/groups.csv` with a `forms` column,
one slash-separated group per row. Local calibration and settled-label settings
are loaded just as they are for the full model.

The exporter checks each group against a local prediction before replacing
`model/cloud_snapshot.json`. Review that file before sharing it. It contains
the fitted weights, calibration parameters, normalized fighter names, smoothed
mention rates, history counts and dates. It excludes transcript text, individual
fight records, raw stats tables, private keys and API credentials.

## Activate and maintain

The repository is public. Only if you want to make the derived data and
weights public, include **just** `model/cloud_snapshot.json` in a change to
`main`. The scheduled workflow reads the snapshot directly from that branch.
The exporter never uploads files or changes git history.

After the snapshot lands, check a matching listing for the cloud source and
export time. The scorer requires both fighters in the fitted history, an
exact match between the contract wording and a fitted phrase group, and a
fight date after the training history. Unknown groups and unsupported records
keep their quotes without a forecast. Removing the snapshot from `main`
disables cloud scoring on the next cloud run.

## Scope

The exported forecast uses the local model's names-only prediction path.
It uses prior fighter mention rates and the event date. Matchup stats are
missing and handled by the fitted preprocessing pipeline. A full local
prediction takes priority and can differ. The cloud forecast is display
only and cannot trigger a watch signal or a paper entry.

Refreshes apply frozen weights. Run the export again after updating history,
rules, or calibration to incorporate those changes. Cloud refresh never
retrains from market prices or its own predictions.
