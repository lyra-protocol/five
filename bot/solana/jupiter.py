"""Jupiter Prediction API client.

Docs: https://developers.jup.ag/docs/prediction

Jupiter lists Polymarket's BTC Up/Down rounds as Solana markets: each round is
an event whose ``metadata.slug`` is the Polymarket slug Five already uses, with
one market per outcome ("Up" and "Down"), each bought on its YES side. Orders
are funded in USDC from a Solana wallet, filled by Jupiter's keepers on the
underlying market, and settle back to the same wallet.
"""

from __future__ import annotations

import threading
import time
from decimal import Decimal
from typing import Any

import requests

BASE_URL = "https://api.jup.ag/prediction/v1"
USDC_MINT = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
MICRO = Decimal(1_000_000)
# Jupiter allows 0.5 requests per second without a key. A free key from
# https://developers.jup.ag/portal raises the limit.
KEYLESS_SPACING_SECONDS = 2.05
KEYED_SPACING_SECONDS = 0.12


def micro(value: Any) -> Decimal:
    """Convert a Jupiter micro-USD value (1,000,000 = $1) to dollars."""
    if value in (None, ""):
        return Decimal(0)
    return Decimal(str(value)) / MICRO


class JupiterError(RuntimeError):
    def __init__(self, message: str, *, status: int | None = None,
                 code: str | None = None, retryable: bool = False):
        super().__init__(message)
        self.status = status
        self.code = code
        self.retryable = retryable


class JupiterPrediction:
    """Thread-safe client that keeps to Jupiter's rate limit."""

    def __init__(self, api_key: str | None = None, *, session=None,
                 base_url: str = BASE_URL, timeout: float = 8.0,
                 clock=time.monotonic, sleep=time.sleep):
        self.api_key = api_key
        self.http = session or requests.Session()
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.clock = clock
        self.sleep = sleep
        self.spacing = KEYED_SPACING_SECONDS if api_key else KEYLESS_SPACING_SECONDS
        self.lock = threading.Lock()
        self.next_at = 0.0
        self.event_cache: dict[str, tuple[float, dict]] = {}

    def close(self):
        if hasattr(self.http, "close"):
            self.http.close()

    # ------------------------------------------------------------------ HTTP

    def _wait_turn(self):
        with self.lock:
            delay = self.next_at - self.clock()
            if delay > 0:
                self.sleep(delay)
            self.next_at = self.clock() + self.spacing

    def _request(self, method: str, path: str, *, params=None, body=None,
                 attempts: int = 3):
        last_error: JupiterError | None = None
        for attempt in range(attempts):
            self._wait_turn()
            headers = {"accept": "application/json"}
            if self.api_key:
                headers["x-api-key"] = self.api_key
            try:
                response = self.http.request(
                    method, f"{self.base_url}{path}", params=params, json=body,
                    headers=headers, timeout=self.timeout)
            except requests.RequestException as error:
                last_error = JupiterError(f"Jupiter is unreachable: {error}",
                                          retryable=True)
                continue
            if response.status_code == 429:
                with self.lock:
                    self.next_at = self.clock() + 3.0
                last_error = JupiterError("Jupiter rate limit reached", status=429,
                                          code="rate_limited", retryable=True)
                continue
            try:
                payload = response.json()
            except ValueError:
                payload = {"message": response.text[:240]}
            if response.status_code >= 400:
                message = (payload.get("message") if isinstance(payload, dict) else None) \
                    or f"Jupiter returned HTTP {response.status_code}"
                code = payload.get("code") if isinstance(payload, dict) else None
                error = JupiterError(message, status=response.status_code, code=code,
                                     retryable=response.status_code >= 500)
                if error.retryable and attempt + 1 < attempts:
                    last_error = error
                    continue
                raise error
            return payload
        raise last_error or JupiterError("Jupiter request failed")

    # ------------------------------------------------------------- Discovery

    def btc_events(self, filter_name: str = "live") -> list[dict]:
        payload = self._request("GET", "/events", params={
            "category": "crypto", "subcategory": "btc", "includeMarkets": "true",
            "filter": filter_name, "start": 0, "end": 20})
        return list(payload.get("data") or [])

    def event_for_slug(self, slug: str) -> dict | None:
        """Find the Jupiter event for a Polymarket round slug, with a short cache."""
        now = self.clock()
        cached = self.event_cache.get(slug)
        if cached and cached[0] > now:
            return cached[1]
        for filter_name in ("live", "upcoming"):
            for event in self.btc_events(filter_name):
                event_slug = (event.get("metadata") or {}).get("slug")
                if event_slug:
                    self.event_cache[event_slug] = (now + 120, event)
            cached = self.event_cache.get(slug)
            if cached:
                return cached[1]
        return None

    def event(self, event_id: str) -> dict:
        return self._request("GET", f"/events/{event_id}",
                             params={"includeMarkets": "true"})

    def market(self, market_id: str) -> dict:
        return self._request("GET", f"/markets/{market_id}")

    def orderbook(self, market_id: str) -> dict | None:
        return self._request("GET", f"/orderbook/{market_id}")

    def trading_status(self) -> bool:
        return bool(self._request("GET", "/trading-status").get("trading_active"))

    # --------------------------------------------------------------- Trading

    def create_buy(self, owner: str, market_id: str, amount_usd: Decimal) -> dict:
        """Build an unsigned USDC buy of the market's YES side."""
        return self._request("POST", "/orders", body={
            "ownerPubkey": owner, "marketId": market_id, "isYes": True,
            "isBuy": True, "depositAmount": str(int(amount_usd * MICRO)),
            "depositMint": USDC_MINT})

    def create_sell(self, owner: str, position_pubkey: str,
                    contracts: Decimal) -> dict:
        """Build an unsigned sell of part or all of a position."""
        return self._request("POST", "/orders", body={
            "ownerPubkey": owner, "positionPubkey": position_pubkey,
            "isYes": True, "isBuy": False, "contractsDecimal": str(contracts)})

    def execute(self, signed_transaction: str, context: dict) -> dict:
        """Submit a signed order. Never retried: a retry could double an order."""
        return self._request("POST", "/execute", body={
            "signedTransaction": signed_transaction, "context": context},
            attempts=1)

    def order_status(self, order_pubkey: str) -> dict:
        return self._request("GET", f"/orders/status/{order_pubkey}")

    def positions(self, owner: str) -> list[dict]:
        payload = self._request("GET", "/positions", params={
            "ownerPubkey": owner, "start": 0, "end": 50})
        return list(payload.get("data") or [])

    def history(self, owner: str, *, start: int = 0, end: int = 50) -> list[dict]:
        payload = self._request("GET", "/history", params={
            "ownerPubkey": owner, "start": start, "end": end})
        return list(payload.get("data") or [])

    def build_claim(self, owner: str, position_pubkey: str) -> dict:
        return self._request("POST", f"/positions/{position_pubkey}/claim",
                             body={"ownerPubkey": owner})
