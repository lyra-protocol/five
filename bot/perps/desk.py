"""Lyra's BTC perps desk on Phoenix: a paper journal with live Solana market data.

Every five hours Lyra scores the last 73 completed hourly Phoenix BTC candles.
It plans a paper trade only when the forecast is inside the model's training
support and the expected return, after a 1.645 standard-error margin, still
beats the round-trip cost estimated from Phoenix's live order book, taker fee
and funding. Otherwise the decision is WAIT, with the reason. A planned trade
enters one hour later and exits four hours after that, both at prices taken
from the live Phoenix book. Hourly Phoenix funding is charged while it is open,
and a 2% stop is checked against the mark price.

Paper only. Lyra's historical screen failed this model, so no order is ever sent.
Every decision and trade is appended to ``data/perps/journal.jsonl``.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import threading
import time
from pathlib import Path

from .model import (CADENCE_MS, ENTRY_DELAY_BARS, HOLDING_BARS, HOUR, LOOKBACK_BARS,
                    UNCERTAINTY_MULTIPLIER, ModelError, load_assessment, load_model,
                    point_at, predict)
from .phoenix import PhoenixClient, PhoenixError, fill_price

SCHEMA = "lyra-phoenix-paper-desk-v1"
SYMBOL = "BTC"
DECISION_WINDOW_MS = 180_000
DECISION_RETRY_MS = 15_000
ENTRY_WINDOW_MS = 120_000
MARKET_REFRESH_MS = 5_000
FUNDING_REFRESH_MS = 60_000
MAX_ASSET_WEIGHT = 0.25
MINIMUM_NOTIONAL_USD = 10
MAX_ENTRY_IMPACT_BPS = 10
EXECUTION_BPS = 3
EXIT_IMPACT_RESERVE_BPS = 10
EXIT_NOTIONAL_MULTIPLIER = 1.1
FUNDING_RATE_MULTIPLIER = 2
FUNDING_PRICE_MULTIPLIER = 1.1
STOP_LOSS_FRACTION = 0.02


def now_ms() -> int:
    return time.time_ns() // 1_000_000


def origin_at(at: int) -> int:
    return at // CADENCE_MS * CADENCE_MS


def percent(value: float) -> str:
    sign = "−" if value < 0 else "+"
    return f"{sign}{abs(value) * 100:.3f}%"


def estimate_cost(book: dict, hourly_funding: float, side: str, notional: float,
                  taker_fee: float, size_decimals: int) -> dict | None:
    """Lyra's conservative round-trip cost, priced on the live Phoenix book."""
    bid, ask = book["bids"][0][0], book["asks"][0][0]
    unit = 10 ** size_decimals
    reserve = ask * (1 + (MAX_ENTRY_IMPACT_BPS + EXECUTION_BPS) / 10_000)
    quantity = math.floor(notional / reserve * unit) / unit
    if quantity <= 0 or quantity * (ask if side == "long" else bid) < MINIMUM_NOTIONAL_USD:
        return None
    buy, sell = fill_price(book["asks"], quantity), fill_price(book["bids"], quantity)
    if buy is None or sell is None:
        return None
    entry_impact = buy / ask - 1 if side == "long" else 1 - sell / bid
    exit_impact = 1 - sell / bid if side == "long" else buy / ask - 1
    if (entry_impact > MAX_ENTRY_IMPACT_BPS / 10_000
            or exit_impact > EXIT_IMPACT_RESERVE_BPS / 10_000):
        return None
    fee_bps = taker_fee * 10_000
    funding_reserve = ((HOLDING_BARS + 1) * abs(hourly_funding)
                       * FUNDING_RATE_MULTIPLIER * FUNDING_PRICE_MULTIPLIER)
    spread = (ask - bid) / bid
    fraction = (((1 + EXIT_NOTIONAL_MULTIPLIER) * fee_bps + 2 * EXECUTION_BPS
                 + EXIT_IMPACT_RESERVE_BPS) / 10_000
                + spread + max(0.0, entry_impact) + funding_reserve)
    return {"quantity": quantity, "round_trip_fraction": fraction, "spread_fraction": spread,
            "entry_impact_fraction": max(0.0, entry_impact),
            "funding_reserve_fraction": funding_reserve, "taker_fee": taker_fee}


def insight(decision: dict, observed: dict) -> dict:
    """Plain commentary on one decision. Deterministic, not an LLM."""
    f = decision.get("forecast")
    observations = (f"Over the last completed hour BTC moved {percent(observed['return_1h'])} "
                    f"on Phoenix, and {percent(observed['return_24h'])} over the last 24 hours.")
    if not f:
        return {"title": "No forecast this round.", "observations": observations,
                "interpretation": "The inputs were not ready in time, so the model did not run.",
                "decision": "Lyra waited. No paper trade was planned."}
    direction = "upward" if f["expectedReturn"] > 0 else "downward"
    if not f["supported"]:
        title = "Outside the model's range."
        interpretation = ("These inputs sit outside the data the model was trained on, "
                          "so its estimate is not treated as a signal.")
    else:
        title = (f"A paper {decision['side']} on Phoenix." if decision["status"] == "PLANNED"
                 else f"An {direction} estimate, not an entry." if direction == "upward"
                 else f"A {direction} estimate, not an entry.")
        interpretation = (f"The model expects {percent(f['expectedReturn'])} over the four hours "
                          f"after a one-hour delay, with a standard error of "
                          f"{abs(f['meanStandardError']) * 100:.3f}%.")
        cost = decision.get("cost") or {}
        if cost.get("round_trip_fraction") is not None:
            interpretation += (f" A round trip on Phoenix's current book is estimated at "
                               f"{cost['round_trip_fraction'] * 100:.3f}%.")
    text = {
        "PLANNED": "The estimate clears its uncertainty margin and Phoenix costs. Lyra plans a paper trade.",
        "NO_NET_EDGE_AFTER_UNCERTAINTY_AND_COSTS":
            "After the uncertainty margin and Phoenix costs there is no edge left. Lyra waits.",
        "OUTSIDE_TRAINING_SUPPORT": "Lyra waits.",
        "COST_OR_DEPTH_UNAVAILABLE": "Phoenix depth or costs could not be priced. Lyra waits.",
    }
    return {"title": title, "observations": observations, "interpretation": interpretation,
            "decision": text.get(decision["status"] if decision["status"] == "PLANNED"
                                 else decision["reason"], "Lyra waits.")}


class PerpsDesk:
    def __init__(self, data: Path, *, client: PhoenixClient | None = None,
                 equity_usd: float | None = None, clock=now_ms):
        self.folder = Path(data) / "perps"
        self.folder.mkdir(parents=True, exist_ok=True)
        self.path = self.folder / "desk.json"
        self.journal = self.folder / "journal.jsonl"
        self.client = client or PhoenixClient()
        self.clock = clock
        self.model = load_model()
        self.assessment = load_assessment()
        self.lock = threading.RLock()
        self.stop_event = threading.Event()
        self.thread: threading.Thread | None = None
        self.market: dict | None = None
        self.market_error: str | None = None
        self.parameters: dict | None = None
        self.funding_points: list[dict] = []
        self.next_market_at = 0
        self.next_funding_at = 0
        self.next_decision_try = 0
        start = float(equity_usd if equity_usd is not None
                      else os.environ.get("LYRA_PERPS_PAPER_EQUITY", "1000"))
        self.state = self._load(start)

    # ------------------------------------------------------------- storage

    def _load(self, start: float) -> dict:
        if self.path.exists():
            state = json.loads(self.path.read_text())
            if state.get("schema") == SCHEMA:
                return state
        at = self.clock()
        state = {"schema": SCHEMA, "symbol": SYMBOL, "mode": "paper", "created_ms": at,
                 "starting_equity_usd": start, "cash_usd": start, "position": None,
                 "pending": None, "decisions": [], "trades": [], "last_origin": None}
        self._record("desk_started", at, starting_equity_usd=start)
        self._save(state)
        return state

    def _save(self, state: dict | None = None):
        temporary = self.path.with_suffix(".tmp")
        temporary.write_text(json.dumps(state or self.state, separators=(",", ":")))
        os.replace(temporary, self.path)

    def _record(self, event: str, at: int, **fields):
        with self.journal.open("a") as handle:
            handle.write(json.dumps({"event": event, "at": at, **fields},
                                    separators=(",", ":")) + "\n")

    # -------------------------------------------------------------- inputs

    def _refresh_market(self, at: int, force: bool = False):
        if not force and at < self.next_market_at and self.market:
            return
        self.next_market_at = at + MARKET_REFRESH_MS
        try:
            if self.parameters is None:
                self.parameters = self.client.market(SYMBOL)
            book = self.client.orderbook(SYMBOL)
            mark = self.client.mark_price(SYMBOL)
            self.market = {"read_at": at, "mark": mark, "book": book,
                           "bid": book["bids"][0][0], "ask": book["asks"][0][0]}
            self.market_error = None
        except (PhoenixError, KeyError, TypeError, ValueError) as error:
            self.market_error = str(error)[:200]

    def _refresh_funding(self, at: int, force: bool = False):
        if not force and at < self.next_funding_at and self.funding_points:
            return
        self.next_funding_at = at + FUNDING_REFRESH_MS
        try:
            self.funding_points = self.client.funding(SYMBOL)
        except (PhoenixError, KeyError, TypeError, ValueError):
            pass

    def _hourly_funding_rate(self) -> float:
        if not self.funding_points:
            return 0.0
        point = self.funding_points[-1]
        return point["per_unit"] / point["mark"] if point["mark"] > 0 else 0.0

    def _market_is_fresh(self, at: int) -> bool:
        return bool(self.market and at - self.market["read_at"] <= 2 * MARKET_REFRESH_MS)

    # ------------------------------------------------------------ decisions

    def _decide(self, origin: int, at: int) -> dict | None:
        """Score the round. Returns None to retry while the decision window is open."""
        try:
            candles = self.client.completed_candles(SYMBOL, origin, LOOKBACK_BARS + 1)
        except PhoenixError:
            candles = []
        if len(candles) < LOOKBACK_BARS + 1 or candles[-1]["t"] != origin - HOUR:
            if at - origin < DECISION_WINDOW_MS:
                return None
            return {"origin": origin, "evaluated_at": at, "status": "WAIT",
                    "reason": "CANDLES_NOT_PUBLISHED_IN_TIME", "forecast": None,
                    "observed": None}
        point = point_at(candles)
        forecast = predict(self.model, point)
        closes = [c["c"] for c in candles]
        observed = {"return_1h": closes[-1] / closes[-2] - 1,
                    "return_24h": closes[-1] / closes[-25] - 1, "close": closes[-1]}
        side = "long" if forecast["expectedReturn"] > 0 else "short"
        decision = {"origin": origin, "evaluated_at": at, "side": side,
                    "entry_at": origin + ENTRY_DELAY_BARS * HOUR,
                    "exit_at": origin + (ENTRY_DELAY_BARS + HOLDING_BARS) * HOUR,
                    "forecast": forecast, "observed": observed,
                    "input_sha256": hashlib.sha256(json.dumps(
                        candles, sort_keys=True).encode()).hexdigest(),
                    "candles_through": candles[-1]["t"] + HOUR}
        if not forecast["supported"]:
            return {**decision, "status": "WAIT", "reason": "OUTSIDE_TRAINING_SUPPORT", "cost": None}
        self._refresh_market(at, force=True)
        self._refresh_funding(at, force=True)
        equity = self.equity(at)
        notional = equity * MAX_ASSET_WEIGHT
        cost = None
        if self._market_is_fresh(at) and self.parameters:
            cost = estimate_cost(self.market["book"], self._hourly_funding_rate(), side, notional,
                                 self.parameters["taker_fee"], self.parameters["size_decimals"])
        if cost is None:
            return {**decision, "status": "WAIT", "reason": "COST_OR_DEPTH_UNAVAILABLE", "cost": None}
        net = (abs(forecast["expectedReturn"])
               - UNCERTAINTY_MULTIPLIER * forecast["meanStandardError"]
               - cost["round_trip_fraction"])
        decision.update(cost=cost, net_edge=net, notional_usd=notional)
        if net > 0:
            return {**decision, "status": "PLANNED", "reason": None}
        return {**decision, "status": "WAIT", "reason": "NO_NET_EDGE_AFTER_UNCERTAINTY_AND_COSTS"}

    def _store_decision(self, decision: dict, at: int):
        if decision.get("observed"):
            decision["insight"] = insight(decision, decision["observed"])
        else:
            decision["insight"] = insight(decision, {"return_1h": 0.0, "return_24h": 0.0})
        self.state["decisions"].insert(0, decision)
        del self.state["decisions"][60:]
        self.state["last_origin"] = decision["origin"]
        if decision["status"] == "PLANNED":
            self.state["pending"] = {k: decision[k] for k in
                                     ("origin", "side", "entry_at", "exit_at", "notional_usd")}
        self._record("decision", at, **{k: v for k, v in decision.items() if k != "insight"})

    # ------------------------------------------------------------- trading

    def _enter(self, at: int):
        pending = self.state["pending"]
        if at - pending["entry_at"] > ENTRY_WINDOW_MS:
            self.state["pending"] = None
            self._record("entry_cancelled", at, origin=pending["origin"], reason="ENTRY_WINDOW_MISSED")
            return
        self._refresh_market(at, force=True)
        self._refresh_funding(at)
        if not self._market_is_fresh(at) or not self.parameters:
            return  # retry until the entry window closes
        cost = estimate_cost(self.market["book"], self._hourly_funding_rate(), pending["side"],
                             pending["notional_usd"], self.parameters["taker_fee"],
                             self.parameters["size_decimals"])
        self.state["pending"] = None
        if cost is None:
            self._record("entry_cancelled", at, origin=pending["origin"], reason="DEPTH_OR_IMPACT_LIMIT")
            return
        quantity = cost["quantity"]
        levels = self.market["book"]["asks" if pending["side"] == "long" else "bids"]
        price = fill_price(levels, quantity)
        fee = price * quantity * self.parameters["taker_fee"]
        direction = 1 if pending["side"] == "long" else -1
        self.state["cash_usd"] -= fee
        self.state["position"] = {
            "origin": pending["origin"], "side": pending["side"], "quantity": quantity,
            "entry_price": price, "opened_at": at, "exit_at": pending["exit_at"],
            "stop_price": price * (1 - direction * STOP_LOSS_FRACTION),
            "fees_usd": fee, "funding_usd": 0.0, "funding_through": at}
        self._record("paper_entry", at, **self.state["position"])

    def _apply_funding(self, at: int):
        position = self.state["position"]
        direction = 1 if position["side"] == "long" else -1
        for point in self.funding_points:
            if position["funding_through"] < point["at"] <= at:
                payment = direction * position["quantity"] * point["per_unit"]
                position["funding_usd"] += payment
                position["funding_through"] = point["at"]
                self.state["cash_usd"] -= payment
                self._record("paper_funding", at, origin=position["origin"],
                             funding_at=point["at"], payment_usd=payment)

    def _exit(self, at: int, reason: str):
        position = self.state["position"]
        self._refresh_market(at, force=True)
        if not self._market_is_fresh(at):
            return  # retry on the next step
        levels = self.market["book"]["bids" if position["side"] == "long" else "asks"]
        price = fill_price(levels, position["quantity"])
        if price is None:
            return
        direction = 1 if position["side"] == "long" else -1
        gross = direction * (price - position["entry_price"]) * position["quantity"]
        fee = price * position["quantity"] * self.parameters["taker_fee"]
        self.state["cash_usd"] += gross - fee
        trade = {"origin": position["origin"], "side": position["side"],
                 "quantity": position["quantity"], "entry_at": position["opened_at"],
                 "entry_price": position["entry_price"], "exit_at": at, "exit_price": price,
                 "exit_reason": reason, "gross_usd": gross,
                 "fees_usd": position["fees_usd"] + fee, "funding_usd": position["funding_usd"],
                 "net_usd": gross - position["fees_usd"] - fee - position["funding_usd"]}
        self.state["trades"].insert(0, trade)
        self.state["position"] = None
        self._record("paper_exit", at, **trade)

    # ---------------------------------------------------------------- loop

    def step(self, at: int | None = None):
        at = self.clock() if at is None else at
        with self.lock:
            self._refresh_market(at)
            origin = origin_at(at)
            if (self.state["last_origin"] != origin and at - origin <= DECISION_WINDOW_MS
                    and at >= self.next_decision_try):
                self.next_decision_try = at + DECISION_RETRY_MS
                try:
                    decision = self._decide(origin, at)
                except ModelError as error:
                    decision = {"origin": origin, "evaluated_at": at, "status": "WAIT",
                                "reason": str(error)[:120], "forecast": None, "observed": None}
                if decision is not None:
                    self._store_decision(decision, at)
            if self.state["pending"] and at >= self.state["pending"]["entry_at"]:
                self._enter(at)
            position = self.state["position"]
            if position:
                self._refresh_funding(at)
                self._apply_funding(at)
                mark = self.market["mark"] if self._market_is_fresh(at) else None
                stopped = mark is not None and (
                    mark <= position["stop_price"] if position["side"] == "long"
                    else mark >= position["stop_price"])
                if at >= position["exit_at"]:
                    self._exit(at, "PLANNED_EXIT")
                elif stopped:
                    self._exit(at, "STOP_LOSS")
            self._save()

    def run(self):
        while not self.stop_event.is_set():
            try:
                self.step()
            except Exception as error:  # keep the journal alive; record and continue
                self._record("desk_error", self.clock(), error=type(error).__name__,
                             message=str(error)[:200])
            self.stop_event.wait(2)

    def start(self):
        self.thread = threading.Thread(target=self.run, name="lyra-perps-desk", daemon=True)
        self.thread.start()

    def close(self):
        self.stop_event.set()
        if self.thread:
            self.thread.join(timeout=5)
        self.client.close()

    # -------------------------------------------------------------- public

    def equity(self, at: int) -> float:
        position = self.state["position"]
        cash = self.state["cash_usd"]
        if not position or not self.market:
            return cash
        direction = 1 if position["side"] == "long" else -1
        return cash + direction * (self.market["mark"] - position["entry_price"]) * position["quantity"]

    def public(self, at: int | None = None) -> dict:
        at = self.clock() if at is None else at
        with self.lock:
            self._refresh_market(at)  # read-only and cached; never decides or trades
            self._refresh_funding(at)
            state = json.loads(json.dumps(self.state))
            market = None
            if self.market:
                bid, ask = self.market["bid"], self.market["ask"]
                market = {"read_at": self.market["read_at"], "mark": self.market["mark"],
                          "bid": bid, "ask": ask, "spread_bps": (ask - bid) / bid * 10_000,
                          "hourly_funding_rate": self._hourly_funding_rate(),
                          "fresh": self._market_is_fresh(at)}
            equity = self.equity(at)
        position = state["position"]
        if position and market:
            direction = 1 if position["side"] == "long" else -1
            position["mark"] = market["mark"]
            position["unrealized_usd"] = direction * (market["mark"] - position["entry_price"]) * position["quantity"]
        trades = state["trades"]
        origin = origin_at(at)
        next_origin = origin + CADENCE_MS
        return {
            "schema": SCHEMA, "name": "Lyra", "asset": SYMBOL, "mode": "paper",
            "venue": "phoenix", "venue_label": "Phoenix · Solana",
            "market_pubkey": (self.parameters or {}).get("market_pubkey"),
            "orders_enabled": False, "server_at": at,
            "model": {**self.assessment, "holding_hours": HOLDING_BARS,
                      "entry_delay_hours": ENTRY_DELAY_BARS, "cadence_hours": CADENCE_MS // HOUR},
            "account": {"starting_equity_usd": state["starting_equity_usd"],
                        "cash_usd": state["cash_usd"], "equity_usd": equity,
                        "net_usd": equity - state["starting_equity_usd"],
                        "trades": len(trades),
                        "wins": sum(1 for t in trades if t["net_usd"] > 0)},
            "market": market, "market_error": self.market_error,
            "position": position, "pending": state["pending"],
            "schedule": {"current_origin": origin, "next_decision_at": next_origin,
                         "decided_current": state["last_origin"] == origin},
            "decisions": state["decisions"][:20], "trades": trades[:50],
        }
