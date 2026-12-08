"""Read-only client for Phoenix perpetuals on Solana.

Docs: https://docs.phoenix.trade/api/index.md

Only public market data is read here: hourly candles, the order book, the mark
price, hourly funding and market parameters. No account, key or signing is used.
"""

from __future__ import annotations

import threading
import time

import requests

BASE_URL = "https://perp-api.phoenix.trade"
HOUR = 3_600_000


class PhoenixError(RuntimeError):
    pass


class PhoenixClient:
    def __init__(self, *, base_url: str = BASE_URL, session=None, timeout: float = 8.0,
                 spacing: float = 0.25, clock=time.monotonic, sleep=time.sleep):
        self.base_url = base_url.rstrip("/")
        self.http = session or requests.Session()
        self.timeout = timeout
        self.spacing = spacing
        self.clock = clock
        self.sleep = sleep
        self.lock = threading.Lock()
        self.next_at = 0.0

    def close(self):
        if hasattr(self.http, "close"):
            self.http.close()

    def _get(self, path: str, params: dict | None = None):
        with self.lock:
            delay = self.next_at - self.clock()
            if delay > 0:
                self.sleep(delay)
            self.next_at = self.clock() + self.spacing
        try:
            response = self.http.get(f"{self.base_url}{path}", params=params,
                                     headers={"accept": "application/json"},
                                     timeout=self.timeout)
        except requests.RequestException as error:
            raise PhoenixError(f"Phoenix is unreachable: {error}") from error
        if response.status_code >= 400:
            raise PhoenixError(f"Phoenix returned HTTP {response.status_code} for {path}")
        try:
            return response.json()
        except ValueError as error:
            raise PhoenixError(f"Phoenix returned invalid JSON for {path}") from error

    def market(self, symbol: str) -> dict:
        row = self._get(f"/v1/view/exchange/market/{symbol}")
        return {"symbol": row["symbol"], "status": row.get("marketStatus"),
                "market_pubkey": row.get("marketPubkey"),
                "taker_fee": float(row["takerFee"]), "maker_fee": float(row["makerFee"]),
                "size_decimals": int(row.get("baseLotsDecimals", 4)),
                "funding_interval_seconds": int(row.get("fundingIntervalSeconds", 3600))}

    def completed_candles(self, symbol: str, now_ms: int, count: int) -> list[dict]:
        """The last ``count`` hourly candles that closed at or before ``now_ms``."""
        rows = self._get(f"/v1/candles/{symbol}", {"timeframe": "1h", "limit": count + 8})
        candles = [{"t": int(r["time"]), "o": float(r["open"]), "h": float(r["high"]),
                    "l": float(r["low"]), "c": float(r["close"]), "v": float(r["volume"]),
                    "n": int(r.get("tradeCount") or 0)}
                   for r in rows if int(r["time"]) % HOUR == 0 and int(r["time"]) + HOUR <= now_ms]
        candles.sort(key=lambda c: c["t"])
        return candles[-count:]

    def orderbook(self, symbol: str) -> dict:
        row = self._get(f"/v1/view/orderbook/{symbol}")
        bids = [(float(p), float(s)) for p, s in row.get("bids") or [] if float(s) > 0]
        asks = [(float(p), float(s)) for p, s in row.get("asks") or [] if float(s) > 0]
        bids.sort(key=lambda level: -level[0])
        asks.sort(key=lambda level: level[0])
        if not bids or not asks or bids[0][0] >= asks[0][0]:
            raise PhoenixError("Phoenix order book is empty or crossed")
        return {"slot": row.get("slot"), "bids": bids, "asks": asks}

    def mark_price(self, symbol: str) -> float:
        row = self._get(f"/v1/market/{symbol}/mark-price")
        return float(row["markPrice"]["price"])

    def funding(self, symbol: str) -> list[dict]:
        """Settled hourly funding. Positive amounts are paid by longs to shorts."""
        row = self._get(f"/v1/funding/overview/{symbol}")
        points = [{"at": int(p["timestamp"]) * 1000,
                   "per_unit": float(p["fundingAmountPerUnit"]),
                   "mark": float(p["markPrice"])} for p in row.get("points") or []]
        points.sort(key=lambda p: p["at"])
        return points


def fill_price(levels: list[tuple[float, float]], quantity: float) -> float | None:
    """Volume-weighted price to take ``quantity`` from the book, or None if too thin."""
    remaining, cost = quantity, 0.0
    for price, size in levels:
        take = min(remaining, size)
        cost += take * price
        remaining -= take
        if remaining <= 1e-12:
            return cost / quantity
    return None
