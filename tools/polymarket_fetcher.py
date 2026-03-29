"""
Polymarket data fetcher.

Usage:
    python tools/polymarket_fetcher.py --since-time <unix_timestamp_or_iso>

Outputs a Markdown document to stdout containing:
- Minutely likelihood history for each active market
- List of bets/trades per market since sinceTime
- Current timestamp
"""

import argparse
import json
import sys
import time
from datetime import datetime, timezone

import requests

GAMMA_BASE = "https://gamma-api.polymarket.com"
CLOB_BASE = "https://clob.polymarket.com"


# ---------------------------------------------------------------------------
# API clients
# ---------------------------------------------------------------------------

class GammaClient:
    def __init__(self, session: requests.Session):
        self._s = session

    def get_active_markets(self) -> list:
        resp = self._s.get(f"{GAMMA_BASE}/markets", params={"active": "true", "closed": "false"}, timeout=30)
        resp.raise_for_status()
        return resp.json()

    def get_price_history(self, condition_id: str, start_ts: int, end_ts: int) -> list:
        try:
            resp = self._s.get(
                f"{GAMMA_BASE}/prices-history",
                params={"market": condition_id, "startTs": start_ts, "endTs": end_ts, "fidelity": 1},
                timeout=30,
            )
            if resp.status_code == 404:
                return []
            resp.raise_for_status()
            data = resp.json()
            # API returns {"history": [...]} or a bare list
            if isinstance(data, dict):
                return data.get("history", [])
            return data
        except requests.JSONDecodeError:
            return []


class ClobClient:
    def __init__(self, session: requests.Session):
        self._s = session

    def get_trades(self, condition_id: str, after_ts: int) -> list:
        try:
            resp = self._s.get(
                f"{CLOB_BASE}/trades",
                params={"market": condition_id, "after": after_ts},
                timeout=30,
            )
            if resp.status_code == 404:
                return []
            resp.raise_for_status()
            data = resp.json()
            if isinstance(data, dict):
                return data.get("data", [])
            return data
        except requests.JSONDecodeError:
            return []


# ---------------------------------------------------------------------------
# Normalisation
# ---------------------------------------------------------------------------

def normalize_price_point(raw: dict) -> dict:
    return {"t": int(raw["t"]), "p": float(raw["p"])}


def normalize_trade(raw: dict) -> dict:
    ts = float(raw.get("timestamp", raw.get("createdAt", 0)))
    # Convert milliseconds to seconds if needed
    if ts > 1e12:
        ts = ts / 1000
    return {
        "timestamp": int(ts),
        "side": raw.get("side", "unknown"),
        "amount": float(raw.get("size", raw.get("matchedAmount", 0))),
        "price": float(raw.get("price", 0)),
        "maker": raw.get("makerAddress", raw.get("maker", "")),
    }


# ---------------------------------------------------------------------------
# Data fetching
# ---------------------------------------------------------------------------

def fetch_all_market_data(gamma: GammaClient, clob: ClobClient, since_ts: int) -> list:
    markets = gamma.get_active_markets()
    if not markets:
        print("ERROR: No active markets returned from Gamma API", file=sys.stderr)
        sys.exit(1)

    now_ts = int(time.time())
    results = []

    for market in markets:
        condition_id = market.get("conditionId") or market.get("condition_id", "")
        question = market.get("question", market.get("title", condition_id))

        if not condition_id:
            continue

        # Fetch price history
        try:
            raw_prices = gamma.get_price_history(condition_id, since_ts, now_ts)
            price_history = [normalize_price_point(p) for p in raw_prices if "t" in p and "p" in p]
        except requests.HTTPError as e:
            print(f"WARNING: price history fetch failed for {condition_id}: {e}", file=sys.stderr)
            price_history = []

        # Fetch trades
        try:
            raw_trades = clob.get_trades(condition_id, since_ts)
            trades = [normalize_trade(t) for t in raw_trades]
        except requests.HTTPError as e:
            print(f"WARNING: trades fetch failed for {condition_id}: {e}", file=sys.stderr)
            trades = []

        results.append({
            "condition_id": condition_id,
            "question": question,
            "price_history": sorted(price_history, key=lambda x: x["t"]),
            "trades": sorted(trades, key=lambda x: x["timestamp"]),
        })

        time.sleep(0.1)

    return results


# ---------------------------------------------------------------------------
# Markdown rendering
# ---------------------------------------------------------------------------

def _fmt_ts(unix_ts: int) -> str:
    return datetime.fromtimestamp(unix_ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M")


def render_markdown(markets: list, since_ts: int, now_ts: int) -> str:
    lines = []
    lines.append("# Polymarket Update\n")
    lines.append(f"**Generated:** {_fmt_ts(now_ts)} UTC  ")
    lines.append(f"**Since:** {_fmt_ts(since_ts)} UTC\n")

    for market in markets:
        lines.append("---\n")
        lines.append(f"## {market['question']}\n")
        lines.append(f"**Condition ID:** `{market['condition_id']}`\n")

        # Likelihood history
        lines.append("### Likelihood History (minutely)\n")
        if market["price_history"]:
            lines.append("| Time (UTC) | Probability |")
            lines.append("|------------|-------------|")
            for point in market["price_history"]:
                lines.append(f"| {_fmt_ts(point['t'])} | {point['p']:.4f} |")
        else:
            lines.append("(No price history available in this period.)")
        lines.append("")

        # Bets / trades
        lines.append("### Bets / Trades\n")
        if market["trades"]:
            lines.append("| Time (UTC) | Side | Amount | Price | Maker |")
            lines.append("|------------|------|--------|-------|-------|")
            for trade in market["trades"]:
                lines.append(
                    f"| {_fmt_ts(trade['timestamp'])} "
                    f"| {trade['side']} "
                    f"| {trade['amount']:.2f} "
                    f"| {trade['price']:.4f} "
                    f"| {trade['maker']} |"
                )
        else:
            lines.append("(No trades in this period.)")
        lines.append("")

    return "\n".join(lines)


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------

def parse_since_time(value: str) -> int:
    if value.lstrip("-").isdigit():
        return int(value)
    try:
        dt = datetime.fromisoformat(value)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp())
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"Cannot parse '{value}' as a Unix timestamp or ISO 8601 datetime. "
            "Examples: 1700000000  or  2024-01-01T00:00:00"
        )


def main():
    parser = argparse.ArgumentParser(
        description="Fetch Polymarket price history and trades, output as Markdown."
    )
    parser.add_argument(
        "--since-time",
        required=True,
        type=parse_since_time,
        metavar="TIMESTAMP",
        help="Start of the fetch window. Unix timestamp (e.g. 1700000000) or ISO 8601 (e.g. 2024-01-01T00:00:00).",
    )
    args = parser.parse_args()

    session = requests.Session()
    session.headers["User-Agent"] = "polyclaw/1.0"

    gamma = GammaClient(session)
    clob = ClobClient(session)

    try:
        markets = fetch_all_market_data(gamma, clob, args.since_time)
    except (requests.ConnectionError, requests.Timeout) as e:
        print(f"ERROR: Network error while fetching Polymarket data: {e}", file=sys.stderr)
        sys.exit(1)

    now_ts = int(time.time())
    output = render_markdown(markets, args.since_time, now_ts)
    print(output)


if __name__ == "__main__":
    main()
