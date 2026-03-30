---
name: polymarket-tracking
description: Track Polymarket prediction market prices and trades. Use when the user asks to update Polymarket data, check prediction market prices, or sync betting history.
---

# Polymarket Tracking Skill

Fetches minutely price history and trade data from Polymarket, then stores it in a token-efficient three-tier layout:

- `data/index.json` — market metadata only (tiny, always read)
- `data/prices/{conditionId}.csv` — append-only price log, CSV with header `t,p` (never read during update)
- `data/bets/{conditionId}.json` — columnar bet arrays (read/write only when new bets exist)

## Workflow

Make a todo list for all the tasks in this workflow and work on them one by one.

### 1. Check Existing Records

Read `data/index.json`. This file is small — it contains only market metadata, not historical data.

- If the file does not exist or cannot be parsed: set `records_exist = false`
- If valid JSON: set `records_exist = true`, extract the `markets` dict

### 2. Determine sinceTime

Calculate the Unix timestamp to fetch from:

```python
import time, json, os

if not records_exist:
    since_ts = int(time.time()) - 168 * 3600   # 7 days back on first run
else:
    timestamps = [m["latest_timestamp"] for m in markets.values() if m.get("latest_timestamp", 0) > 0]
    since_ts = max(timestamps) if timestamps else int(time.time()) - 168 * 3600
```

### 3. Run the Fetcher Tool

```bash
python tools/polymarket_fetcher.py --since-time {since_ts}
```

Capture stdout as the tool output. If the exit code is non-zero, stop immediately and report the stderr output to the user.

### 4. Parse Tool Output

The tool outputs Markdown. Parse it structurally:

- Each `## {question}` heading begins a market section
- The line `**Condition ID:** \`{conditionId}\`` gives the conditionId for that section
- The `### Likelihood History (minutely)` table rows have columns `Time (UTC)` and `Probability`
  - Convert `Time (UTC)` strings (`YYYY-MM-DD HH:MM`) back to Unix timestamps (treat as UTC)
- The `### Bets / Trades` table rows have columns `Time (UTC)`, `Side`, `Amount`, `Price`, `Maker`
  - Convert `Time (UTC)` the same way
- `(No price history available in this period.)` → empty price list for this market
- `(No trades in this period.)` → empty trades list for this market

### 5. Merge and Update Records

Load `data/index.json` or start with:
```json
{"last_updated": "", "markets": {}}
```

**5a. Mark gone-inactive markets**

Build `active_ids` = set of conditionIds present in the tool output.

For each conditionId already in `index["markets"]` that is NOT in `active_ids`:
```python
index["markets"][cid]["status"] = "inactive"
# Leave data files completely untouched
```

**5b. For each market in tool output**

```python
if cid not in index["markets"]:
    # New market
    index["markets"][cid] = {
        "question": question,
        "status": "active",
        "latest_timestamp": 0,
        "price_count": 0,
        "bet_count": 0,
    }
elif index["markets"][cid]["status"] == "inactive":
    # Re-activated
    index["markets"][cid]["status"] = "active"
```

**5c. Append prices — zero read cost**

Since `since_ts` equals `latest_timestamp`, new price points are always beyond stored history. No deduplication or file read needed — simply append new CSV rows:

```bash
mkdir -p data/prices

# Create file with header if it doesn't exist yet
if [ ! -f "data/prices/{conditionId}.csv" ]; then
  echo "t,p" > "data/prices/{conditionId}.csv"
fi

# Append one row per price point: unix_timestamp,probability
printf '1700000060,0.6600\n1700000120,0.6400\n' >> "data/prices/{conditionId}.csv"
```

Build the printf argument by formatting each new price point as `{t},{p:.4f}\n`.

Update the index entry:
```python
if new_prices:
    index["markets"][cid]["latest_timestamp"] = max(
        index["markets"][cid]["latest_timestamp"],
        max(p["t"] for p in new_prices)
    )
    index["markets"][cid]["price_count"] += len(new_prices)
```

**5d. Merge bets — read only when new bets exist**

Skip this step entirely if there are no new trades for the market.

If new trades exist:
```python
import json, os

bets_path = f"data/bets/{cid}.json"
if os.path.exists(bets_path):
    bets = json.load(open(bets_path))
else:
    bets = {"t": [], "side": [], "amount": [], "price": [], "maker": []}

# Deduplicate: build set of existing (t, maker, side) keys
existing_keys = set(zip(bets["t"], bets["maker"], bets["side"]))

for trade in sorted(new_trades, key=lambda x: x["timestamp"]):
    key = (trade["timestamp"], trade["maker"], trade["side"])
    if key not in existing_keys:
        bets["t"].append(trade["timestamp"])
        bets["side"].append(trade["side"])
        bets["amount"].append(trade["amount"])
        bets["price"].append(trade["price"])
        bets["maker"].append(trade["maker"])
        existing_keys.add(key)

# Keep sorted by t
order = sorted(range(len(bets["t"])), key=lambda i: bets["t"][i])
for col in ("t", "side", "amount", "price", "maker"):
    bets[col] = [bets[col][i] for i in order]

os.makedirs("data/bets", exist_ok=True)
with open(bets_path, "w") as f:
    json.dump(bets, f)

# Update index
index["markets"][cid]["latest_timestamp"] = max(
    index["markets"][cid]["latest_timestamp"],
    max(t["timestamp"] for t in new_trades)
)
index["markets"][cid]["bet_count"] = len(bets["t"])
```

**5e. Write index**

```python
import json, os
from datetime import datetime, timezone

index["last_updated"] = datetime.now(timezone.utc).isoformat()
os.makedirs("data", exist_ok=True)
with open("data/index.json", "w") as f:
    json.dump(index, f, indent=2)
```

### 6. Confirm to User

Report a summary in this format:

```
Polymarket records updated — {index["last_updated"]}

Active markets updated : {count of markets with new data}
Newly added markets    : {list of questions for new conditionIds}
Newly inactive markets : {list of questions for newly inactive conditionIds}
New price points       : {total new price points appended}
New trades             : {total new trades merged}
Markets with no data   : {list of questions that returned empty history and empty trades}
```

## Data Layout Reference

```
data/
  index.json                 ← always read; O(markets) size regardless of history
  prices/
    {conditionId}.csv        ← append-only; header: t,p; pd.read_csv(path) for plotting
  bets/
    {conditionId}.json       ← columnar; pd.DataFrame(json.load(f)) for plotting
```

Plotting prices:
```python
import pandas as pd
df = pd.read_csv("data/prices/{conditionId}.csv")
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
