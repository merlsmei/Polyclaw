"""
Polymarket sync — orchestrates fetching and record storage.

Usage:
    python tools/polymarket_sync.py

Reads data/index.json to determine the fetch window, calls polymarket_fetcher.py,
merges results into the data/ store, then prints a summary to stdout.

Data layout:
    data/index.json                  — market metadata + latest_timestamp (always small)
    data/prices/{conditionId}.jsonl  — append-only minutely price log
    data/bets/{conditionId}.json     — columnar bets, read/write only when new bets
"""

import json
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from re import compile as re_compile

RECORDS_DIR = Path("data")
FETCHER = Path("tools/polymarket_fetcher.py")

# Regex patterns for parsing the fetcher's Markdown output
_RE_CONDITION_ID = re_compile(r"\*\*Condition ID:\*\*\s+`([^`]+)`")
_RE_PRICE_ROW = re_compile(r"^\|\s*(\d{4}-\d{2}-\d{2} \d{2}:\d{2})\s*\|\s*([\d.]+)\s*\|")
_RE_TRADE_ROW = re_compile(
    r"^\|\s*(\d{4}-\d{2}-\d{2} \d{2}:\d{2})\s*\|\s*(\w+)\s*\|\s*([\d.]+)\s*\|\s*([\d.]+)\s*\|\s*(.*?)\s*\|"
)


# ---------------------------------------------------------------------------
# Index helpers
# ---------------------------------------------------------------------------

def load_index(records_dir: Path) -> dict:
    path = records_dir / "index.json"
    if path.exists():
        try:
            return json.loads(path.read_text())
        except (json.JSONDecodeError, OSError):
            pass
    return {"last_updated": "", "markets": {}}


def save_index(records_dir: Path, index: dict):
    records_dir.mkdir(parents=True, exist_ok=True)
    (records_dir / "index.json").write_text(json.dumps(index, indent=2))


# ---------------------------------------------------------------------------
# sinceTime determination
# ---------------------------------------------------------------------------

def determine_since_ts(index: dict) -> int:
    markets = index.get("markets", {})
    timestamps = [m["latest_timestamp"] for m in markets.values() if m.get("latest_timestamp", 0) > 0]
    if timestamps:
        return max(timestamps)
    return int(time.time()) - 168 * 3600


# ---------------------------------------------------------------------------
# Fetcher invocation
# ---------------------------------------------------------------------------

def run_fetcher(since_ts: int) -> str:
    try:
        result = subprocess.run(
            [sys.executable, str(FETCHER), "--since-time", str(since_ts)],
            capture_output=True,
            text=True,
            check=True,
        )
        return result.stdout
    except subprocess.CalledProcessError as e:
        print(e.stderr, file=sys.stderr)
        sys.exit(1)


# ---------------------------------------------------------------------------
# Markdown parsing
# ---------------------------------------------------------------------------

def _parse_utc_str(s: str) -> int:
    dt = datetime.strptime(s, "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc)
    return int(dt.timestamp())


def parse_fetcher_output(markdown: str) -> list:
    """Parse the Markdown produced by polymarket_fetcher.py into a list of market dicts."""
    markets = []
    # Split into sections on '## ' headings (skip the document header)
    sections = markdown.split("\n## ")
    for section in sections[1:]:
        lines = section.splitlines()
        question = lines[0].strip()

        condition_id = None
        price_history = []
        trades = []

        in_price_table = False
        in_trade_table = False

        for line in lines[1:]:
            # Condition ID
            m = _RE_CONDITION_ID.search(line)
            if m:
                condition_id = m.group(1)
                continue

            # Section headers
            if "### Likelihood History" in line:
                in_price_table = True
                in_trade_table = False
                continue
            if "### Bets / Trades" in line:
                in_trade_table = True
                in_price_table = False
                continue

            # Skip table header / separator rows
            if line.startswith("| Time") or line.startswith("|---"):
                continue

            # No-data sentinels
            if "(No price history available" in line or "(No trades in this period" in line:
                continue

            if in_price_table:
                m = _RE_PRICE_ROW.match(line)
                if m:
                    price_history.append({
                        "t": _parse_utc_str(m.group(1)),
                        "p": float(m.group(2)),
                    })

            elif in_trade_table:
                m = _RE_TRADE_ROW.match(line)
                if m:
                    trades.append({
                        "timestamp": _parse_utc_str(m.group(1)),
                        "side": m.group(2),
                        "amount": float(m.group(3)),
                        "price": float(m.group(4)),
                        "maker": m.group(5),
                    })

        if condition_id:
            markets.append({
                "condition_id": condition_id,
                "question": question,
                "price_history": price_history,
                "trades": trades,
            })

    return markets


# ---------------------------------------------------------------------------
# Record storage helpers
# ---------------------------------------------------------------------------

def append_prices(records_dir: Path, condition_id: str, new_points: list):
    if not new_points:
        return
    prices_dir = records_dir / "prices"
    prices_dir.mkdir(parents=True, exist_ok=True)
    path = prices_dir / f"{condition_id}.jsonl"
    with path.open("a") as f:
        for point in new_points:
            f.write(json.dumps(point) + "\n")


def _columnar_to_rows(data: dict) -> list:
    """Convert columnar JSON {field: [values]} to list of row dicts."""
    if not data:
        return []
    keys = list(data.keys())
    return [dict(zip(keys, vals)) for vals in zip(*[data[k] for k in keys])]


def _rows_to_columnar(rows: list) -> dict:
    """Convert list of row dicts to columnar JSON."""
    if not rows:
        return {}
    keys = list(rows[0].keys())
    return {k: [r[k] for r in rows] for k in keys}


def merge_bets(records_dir: Path, condition_id: str, new_trades: list) -> int:
    if not new_trades:
        return 0

    bets_dir = records_dir / "bets"
    bets_dir.mkdir(parents=True, exist_ok=True)
    path = bets_dir / f"{condition_id}.json"

    existing_rows = []
    if path.exists():
        try:
            existing_rows = _columnar_to_rows(json.loads(path.read_text()))
        except (json.JSONDecodeError, OSError, KeyError):
            existing_rows = []

    # Deduplicate by (timestamp, maker, side)
    seen = {(r["timestamp"], r["maker"], r["side"]) for r in existing_rows}
    added = 0
    for trade in new_trades:
        key = (trade["timestamp"], trade["maker"], trade["side"])
        if key not in seen:
            existing_rows.append(trade)
            seen.add(key)
            added += 1

    if added:
        existing_rows.sort(key=lambda r: r["timestamp"])
        path.write_text(json.dumps(_rows_to_columnar(existing_rows), indent=2))

    return added


# ---------------------------------------------------------------------------
# Main merge logic
# ---------------------------------------------------------------------------

def update_records(records_dir: Path, index: dict, fetcher_markets: list) -> dict:
    active_ids = {m["condition_id"] for m in fetcher_markets}
    markets_index = index.setdefault("markets", {})

    new_market_count = 0
    reactivated_count = 0
    gone_inactive_count = 0
    total_new_prices = 0
    total_new_bets = 0

    # Mark gone-inactive markets
    for cid, entry in markets_index.items():
        if cid not in active_ids and entry.get("status") != "inactive":
            entry["status"] = "inactive"
            gone_inactive_count += 1

    # Process each active market
    for market in fetcher_markets:
        cid = market["condition_id"]
        entry = markets_index.get(cid)

        if entry is None:
            # Brand new market
            entry = {
                "question": market["question"],
                "status": "active",
                "latest_timestamp": 0,
                "price_count": 0,
                "bet_count": 0,
            }
            markets_index[cid] = entry
            new_market_count += 1
        elif entry.get("status") == "inactive":
            entry["status"] = "active"
            reactivated_count += 1

        # Always update question in case it changed
        entry["question"] = market["question"]

        append_prices(records_dir, cid, market["price_history"])
        new_prices = len(market["price_history"])
        total_new_prices += new_prices

        new_bets = merge_bets(records_dir, cid, market["trades"])
        total_new_bets += new_bets

        # Advance latest_timestamp high-water mark
        ts_candidates = [entry.get("latest_timestamp", 0)]
        ts_candidates += [p["t"] for p in market["price_history"]]
        ts_candidates += [t["timestamp"] for t in market["trades"]]
        entry["latest_timestamp"] = max(ts_candidates)
        entry["price_count"] = entry.get("price_count", 0) + new_prices
        entry["bet_count"] = entry.get("bet_count", 0) + new_bets

    index["last_updated"] = datetime.now(tz=timezone.utc).isoformat()
    save_index(records_dir, index)

    return {
        "active": len(active_ids),
        "new_markets": new_market_count,
        "reactivated": reactivated_count,
        "gone_inactive": gone_inactive_count,
        "new_prices": total_new_prices,
        "new_bets": total_new_bets,
    }


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main():
    index = load_index(RECORDS_DIR)
    since_ts = determine_since_ts(index)

    since_iso = datetime.fromtimestamp(since_ts, tz=timezone.utc).isoformat()
    print(f"Fetching Polymarket data since {since_iso} …", flush=True)

    markdown = run_fetcher(since_ts)
    fetcher_markets = parse_fetcher_output(markdown)

    if not fetcher_markets:
        print("WARNING: No markets parsed from fetcher output.", file=sys.stderr)

    summary = update_records(RECORDS_DIR, index, fetcher_markets)

    print(f"\nPolymarket sync complete — {datetime.now(tz=timezone.utc).isoformat()}")
    print(f"Since:               {since_iso}")
    print()
    print(f"Markets active:      {summary['active']}")
    print(f"New markets:         {summary['new_markets']}")
    print(f"Reactivated:         {summary['reactivated']}")
    print(f"Gone inactive:       {summary['gone_inactive']}")
    print(f"New price points:    {summary['new_prices']}")
    print(f"New bets:            {summary['new_bets']}")


if __name__ == "__main__":
    main()
