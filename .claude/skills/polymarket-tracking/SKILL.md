---
name: polymarket-tracking
description: Track Polymarket prediction market prices and trades. Use when the user asks to update Polymarket data, check prediction market prices, or sync betting history.
---

# Polymarket Tracking Skill

Syncs Polymarket prediction-market price history and trades into local storage under `data/`.
All logic lives in Python scripts under `tools/` — this skill is a thin orchestrator.

## Workflow

### Step 1 — Run the sync tool

From the project root, run:

```bash
python tools/polymarket_sync.py
```

Capture both stdout and stderr. If the exit code is non-zero, report the error output to the user and stop.

The script handles everything internally:
- Reads `data/index.json` to find the latest stored timestamp
- If no records exist, fetches from 168 hours ago
- Calls `tools/polymarket_fetcher.py` with the determined `--since-time`
- Merges new price points into `data/prices/{conditionId}.jsonl` (append-only)
- Merges new bets into `data/bets/{conditionId}.json` (columnar, deduplicated)
- Marks markets gone inactive if they no longer appear in the active list
- Updates `data/index.json` with metadata and the new high-water timestamp

### Step 2 — Report to user

Show the summary printed by the tool to the user as-is. Example output:

```
Fetching Polymarket data since 2024-01-24T12:00:00+00:00 …

Polymarket sync complete — 2024-01-31T12:05:22+00:00
Since:               2024-01-24T12:00:00+00:00

Markets active:      47
New markets:         3
Reactivated:         0
Gone inactive:       1
New price points:    12341
New bets:            88
```

## Data Layout Reference

```
data/
  index.json                    ← market metadata + latest_timestamp (always small)
  prices/{conditionId}.jsonl    ← append-only; one {"t":...,"p":...} per line
  bets/{conditionId}.json       ← columnar; read/write only when new bets arrive
```

Plotting prices:
```python
import pandas as pd
df = pd.read_json("data/prices/{conditionId}.jsonl", lines=True)
# df has columns: t (Unix timestamp), p (probability 0–1)
df["dt"] = pd.to_datetime(df["t"], unit="s", utc=True)
df.plot(x="dt", y="p")
```

Plotting bets:
```python
import json, pandas as pd
df = pd.DataFrame(json.load(open("data/bets/{conditionId}.json")))
# df has columns: t, side, amount, price, maker
```
