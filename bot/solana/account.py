"""Five's exchange account on Solana.

``JupiterAccount`` has the same interface as ``PolymarketAccount``, so the
strategy, trading sessions, API and dashboard run unchanged. Only the venue
changes:

* Orders are built by Jupiter's Prediction API, checked, signed by a Solana
  key that stays on this machine, and submitted through Jupiter. Jupiter's
  keepers fill them on the same Polymarket round within a few seconds.
* Orders are paid in USDC on Solana and winnings are paid back to the same
  wallet. Claimable winnings are collected automatically.
* The minimum order is $5 (Jupiter's limit, not Polymarket's $1).
* A buy is bounded before it is signed: Five refuses the transaction when
  Jupiter's encoded maximum fill price, or the all-in cost per contract, is
  above the strategy limit. The transaction itself cannot fill above that
  maximum price.
"""

from __future__ import annotations

import json
import os
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, ROUND_FLOOR
from pathlib import Path
from typing import Any, Literal

from ..account import AutomaticOrderSubmissionError, PolymarketAccount, _first, _load_local_env, _plain
from .jupiter import USDC_MINT, JupiterError, JupiterPrediction, micro
from .rpc import PUBLIC_RPC, SolanaRpc, SolanaRpcError
from .signer import SolanaSigner, UnsafeTransaction

MINIMUM_ORDER_USD = Decimal("5")
# SOL covers network fees and the rent of the order and position accounts.
MINIMUM_FEE_BALANCE_SOL = Decimal("0.005")
PREVIEW_SECONDS = 12
FILL_TIMEOUT_SECONDS = 15
CLAIM_RETRY_SECONDS = 300


def explorer(kind: str, value: str | None) -> str | None:
    return f"https://solscan.io/{kind}/{value}" if value else None


@dataclass(frozen=True)
class SolanaConfiguration:
    private_key: str | None
    keypair_path: str | None
    rpc_url: str
    jupiter_api_key: str | None

    @classmethod
    def read(cls) -> "SolanaConfiguration":
        env = _load_local_env()
        return cls(
            private_key=_first(env, "SOLANA_PRIVATE_KEY"),
            keypair_path=_first(env, "SOLANA_KEYPAIR_PATH"),
            rpc_url=_first(env, "SOLANA_RPC_URL") or PUBLIC_RPC,
            jupiter_api_key=_first(env, "JUP_API_KEY", "JUPITER_API_KEY"),
        )

    @property
    def complete(self) -> bool:
        return bool(self.private_key or self.keypair_path)


class JupiterAccount:
    """Thread-safe Solana account facade for manual and automated orders."""

    venue = "solana"
    venue_label = "Solana · Jupiter"
    minimum_order_usd = MINIMUM_ORDER_USD

    # Live-round checks are venue independent: they read Five's own stream.
    _market_state = PolymarketAccount._market_state
    _mark_positions = PolymarketAccount._mark_positions
    _assert_live_market = PolymarketAccount._assert_live_market

    def __init__(self, data: Path, live_store, *, configuration: SolanaConfiguration | None = None,
                 signer: SolanaSigner | None = None, jupiter: JupiterPrediction | None = None,
                 rpc: SolanaRpc | None = None, clock=time.time, sleep=time.sleep):
        self.data = data
        self.live_store = live_store
        self.clock = clock
        self.sleep = sleep
        self.configuration = configuration or SolanaConfiguration.read()
        self.signer = signer
        self.jupiter = jupiter or JupiterPrediction(self.configuration.jupiter_api_key)
        self.rpc = rpc or SolanaRpc(self.configuration.rpc_url)
        self.lock = threading.RLock()
        self.previews: dict[str, dict[str, Any]] = {}
        self.cached_account: dict[str, Any] | None = None
        self.cached_at = 0.0
        self.error: str | None = None
        self.claim_attempts: dict[str, float] = {}
        self.audit_path = data / "real-trading" / "solana-orders.jsonl"

    # ---------------------------------------------------------------- setup

    @property
    def configured(self) -> bool:
        return self.signer is not None or self.configuration.complete

    def _signer(self) -> SolanaSigner:
        if self.signer is not None:
            return self.signer
        if self.configuration.private_key:
            self.signer = SolanaSigner.from_secret(self.configuration.private_key)
        elif self.configuration.keypair_path:
            self.signer = SolanaSigner.from_file(self.configuration.keypair_path)
        else:
            raise RuntimeError("Set SOLANA_PRIVATE_KEY or SOLANA_KEYPAIR_PATH in .env")
        return self.signer

    def close(self):
        with self.lock:
            self.jupiter.close()
            self.rpc.close()

    def _audit(self, event: str, **fields):
        self.audit_path.parent.mkdir(parents=True, exist_ok=True)
        record = {"event": event, "recorded_ms": int(self.clock() * 1000),
                  "venue": self.venue, **fields}
        with self.audit_path.open("a", buffering=1) as handle:
            handle.write(json.dumps(_plain(record), separators=(",", ":")) + "\n")

    # ------------------------------------------------------------- snapshot

    @staticmethod
    def _round_slug(event: dict) -> str | None:
        begin = event.get("beginAt")
        tags = event.get("tags") or []
        if begin in (None, "") or event.get("subcategory") not in (None, "btc"):
            return None
        length = "15m" if "15m" in tags else "5m" if "5m" in tags else None
        return f"btc-updown-{length}-{int(float(begin))}" if length else None

    def _position(self, row: dict) -> dict:
        market = row.get("marketMetadata") or {}
        event = row.get("eventMetadata") or {}
        result = market.get("result")
        contracts = Decimal(str(row.get("contractsDecimal") or 0))
        if result == "yes":
            price = Decimal(1)
        elif result == "no":
            price = Decimal(0)
        else:
            price = micro(row.get("markPriceUsd"))
        close_time = market.get("closeTime") or event.get("closeTime")
        return {
            "position_pubkey": row.get("pubkey"),
            "market_id": row.get("marketId"),
            "token_id": None,
            "slug": self._round_slug(event),
            "title": event.get("title"),
            "outcome": market.get("title"),
            "size": str(contracts),
            "avg_price": str(micro(row.get("avgPriceUsd"))),
            "initial_value": str(micro(row.get("totalCostUsd"))),
            "current_value": str(contracts * price),
            "current_price": str(price),
            "cash_pnl": str(contracts * price - micro(row.get("totalCostUsd"))
                            - micro(row.get("feesPaidUsd"))),
            "fees_paid": str(micro(row.get("feesPaidUsd"))),
            "realized_pnl": str(micro(row.get("realizedPnlUsd"))),
            "redeemable": bool(row.get("claimable")),
            "claimable": bool(row.get("claimable")),
            "claimed": bool(row.get("claimed")),
            "result": result,
            "payout_usdc": str(micro(row.get("payoutUsd"))),
            "end_date": (datetime.fromtimestamp(int(close_time), timezone.utc).isoformat()
                         if close_time else None),
            "explorer_url": explorer("account", row.get("pubkey")),
        }

    def _label_live_tokens(self, positions: list[dict]) -> list[dict]:
        """Attach the live round's token id so positions get a live mark."""
        market = self.live_store.market_snapshot() if self.live_store is not None else None
        if not market:
            return positions
        tokens = {label.lower(): token for token, label in (market.get("tokens") or {}).items()}
        for row in positions:
            if row.get("slug") == market.get("slug") and row.get("outcome"):
                row["token_id"] = tokens.get(str(row["outcome"]).lower())
        return positions

    def _remote_snapshot(self):
        owner = self._signer().address
        usdc = self.rpc.token_balance(owner, USDC_MINT)
        sol = self.rpc.sol_balance(owner)
        positions = [self._position(row) for row in self.jupiter.positions(owner)
                     if not row.get("claimed")]
        self._claim_ready(owner, positions)
        return {
            "connected": True,
            "venue": self.venue,
            "venue_label": self.venue_label,
            "wallet": owner,
            "signer": owner,
            "wallet_type": "solana",
            "balance_usdc": str(usdc),
            "sol_balance": str(sol),
            "allowance_ready": sol >= MINIMUM_FEE_BALANCE_SOL,
            "fee_balance_ready": sol >= MINIMUM_FEE_BALANCE_SOL,
            "minimum_order_usdc": str(self.minimum_order_usd),
            "explorer_url": explorer("account", owner),
            "positions": self._label_live_tokens(positions),
            "open_orders": [],
        }

    def snapshot(self, *, force=False):
        with self.lock:
            configured = self.configured
            if configured and (force or self.cached_account is None
                               or self.clock() - self.cached_at >= 5):
                try:
                    self.cached_account = self._remote_snapshot()
                    self.cached_at = self.clock()
                    self.error = None
                except Exception as error:  # The API reports the state instead of crashing.
                    self.error = f"{type(error).__name__}: {str(error)[:240]}"
            base = dict(self.cached_account or {
                "connected": False, "venue": self.venue, "venue_label": self.venue_label,
                "wallet": None, "signer": None, "wallet_type": "solana",
                "balance_usdc": None, "sol_balance": None, "allowance_ready": False,
                "minimum_order_usdc": str(self.minimum_order_usd),
                "positions": [], "open_orders": [],
            })
            if self.error:
                base["connected"] = False
            base.update({
                "configured": configured,
                "error": self.error,
                "updated_ms": int(self.cached_at * 1000) if self.cached_at else None,
            })
            base["positions"] = self._mark_positions(base["positions"])
            portfolio = sum((Decimal(str(row.get("current_value") or 0))
                             for row in base["positions"]), Decimal(0))
            cash = Decimal(str(base.get("balance_usdc") or 0))
            base["portfolio_value_usdc"] = str(portfolio)
            base["account_value_usdc"] = str(cash + portfolio)
            base["current_market"] = self._market_state()
            return base

    # ---------------------------------------------------------------- claims

    def _claim_ready(self, owner: str, positions: list[dict]):
        """Collect winnings straight back to the wallet instead of waiting a day."""
        now = self.clock()
        for row in positions:
            pubkey = row.get("position_pubkey")
            if not row.get("claimable") or not pubkey:
                continue
            if now - self.claim_attempts.get(pubkey, 0) < CLAIM_RETRY_SECONDS:
                continue
            self.claim_attempts[pubkey] = now
            try:
                built = self.jupiter.build_claim(owner, pubkey)
                if not built.get("transaction"):
                    continue
                signed = self._signer().sign(built["transaction"])
                signature = self.rpc.send(signed)
                self._audit("claim_submitted", position_pubkey=pubkey, slug=row.get("slug"),
                            outcome=row.get("outcome"), payout_usdc=row.get("payout_usdc"),
                            signature=signature, explorer_url=explorer("tx", signature))
                row["claim_signature"] = signature
            except (JupiterError, SolanaRpcError, UnsafeTransaction) as error:
                self._audit("claim_failed", position_pubkey=pubkey,
                            message=str(error)[:240])

    # -------------------------------------------------------------- markets

    def _jupiter_market(self, slug: str, outcome: str) -> dict:
        event = self.jupiter.event_for_slug(slug)
        if not event:
            raise ValueError("Jupiter does not list this round")
        market = next((row for row in event.get("markets") or []
                       if str(row.get("title")).lower() == str(outcome).lower()), None)
        if market is None:
            raise ValueError(f"Jupiter has no {outcome} market for this round")
        if market.get("status") != "open":
            raise ValueError("Jupiter is no longer accepting orders for this round")
        return market

    @staticmethod
    def _order_numbers(build: dict) -> dict:
        order = build.get("order") or {}
        contracts = Decimal(str(order.get("contractsDecimal") or 0))
        cost = micro(order.get("orderCostUsd"))
        fee = micro(order.get("estimatedTotalFeeUsd"))
        return {
            "order_pubkey": order.get("orderPubkey"),
            "position_pubkey": order.get("positionPubkey"),
            "contracts": contracts,
            "order_cost": cost,
            "fee": fee,
            "average_price": micro(order.get("newAvgPriceUsd")),
            "maximum_fill_price": micro(order.get("maxBuyPriceUsd")),
            "minimum_sell_price": micro(order.get("minSellPriceUsd")),
            "all_in_price": (cost / contracts) if contracts > 0 else None,
        }

    # ---------------------------------------------------------------- fills

    def _fill_details(self, status: dict) -> dict | None:
        filled = next((item for item in reversed(status.get("history") or [])
                       if item.get("eventType") == "order_filled"), None)
        info = (filled or {}).get("fillInfo") or {}
        contracts = Decimal(str(info.get("filledContractsDecimal") or 0))
        if contracts <= 0:
            return None
        principal = micro(info.get("totalCostUsd"))
        return {
            "contracts": contracts,
            "principal": principal,
            "fee": micro(info.get("feeUsd")),
            "average_price": micro(info.get("avgFillPriceUsd")) or (principal / contracts),
            "signature": filled.get("signature"),
        }

    def _wait_for_fill(self, order_pubkey: str, timeout_seconds: float) -> dict:
        """Poll Jupiter until its keeper fills or refunds the order."""
        deadline = time.monotonic() + timeout_seconds
        latest: dict = {"status": "created"}
        while True:
            try:
                latest = self.jupiter.order_status(order_pubkey)
            except JupiterError:
                latest = {"status": latest.get("status", "created")}
            if latest.get("status") in ("filled", "failed"):
                return latest
            if time.monotonic() >= deadline:
                return latest
            self.sleep(0.5)

    def _fill_result(self, order_pubkey: str, status: dict, extra: dict) -> dict:
        state = status.get("status")
        details = self._fill_details(status) if state == "filled" else None
        if state == "filled" and details is not None:
            return {
                **extra, "ok": True, "status": "matched",
                "order_id": order_pubkey,
                "making_amount": str(details["principal"]),
                "taking_amount": str(details["contracts"]),
                "estimated_price": str(details["average_price"]),
                "fee_usd": str(details["fee"]),
                "fill_signature": details["signature"],
                "settlement_status": "confirmed",
                "fill_explorer_url": explorer("tx", details["signature"]),
            }
        if state == "failed":
            return {**extra, "ok": False, "code": "fok_not_filled", "retryable": True,
                    "order_id": order_pubkey,
                    "message": "Jupiter could not fill the order within its price limit; "
                               "the USDC was returned"}
        return {**extra, "ok": True, "status": "delayed", "order_id": order_pubkey,
                "message": "The order is on Solana and waiting for Jupiter's keeper"}

    def confirm_automatic_order(self, order_id: str, token_id: str):
        """Reconcile a delayed order once its round has resolved."""
        with self.lock:
            if not order_id:
                return None
            status = self._wait_for_fill(order_id, timeout_seconds=0)
            details = self._fill_details(status) if status.get("status") == "filled" else None
            if details is None:
                return None
            return {"status": "matched", "making_amount": str(details["principal"]),
                    "taking_amount": str(details["contracts"]),
                    "estimated_price": str(details["average_price"]),
                    "fee_usd": str(details["fee"]),
                    "fill_signature": details["signature"],
                    "delayed_confirmation": True, "settlement_status": "confirmed"}

    def _submit(self, build: dict, signed: str) -> dict:
        context = (build.get("execution") or {}).get("context")
        if context is None:
            raise ValueError("Jupiter returned no execution context")
        response = self.jupiter.execute(signed, context)
        if str(response.get("status")) != "Success" or response.get("error"):
            return {"ok": False, "code": "execution_failed", "retryable": True,
                    "message": str(response.get("error") or "Solana did not accept the order")[:240],
                    "signature": response.get("signature")}
        return {"ok": True, "signature": response.get("signature")}

    # ------------------------------------------------------------- automatic

    def automatic_buy(self, *, run_id: str, slug: str, outcome: str,
                      amount_usd: Decimal, maximum_price: Decimal,
                      signal_ask: Decimal | None = None,
                      maximum_adverse_price_move: Decimal | None = None,
                      minimum_entry_price: Decimal | None = None,
                      maximum_all_in_price: Decimal | None = None):
        """Submit one bounded buy for an already-activated real session."""
        with self.lock:
            started = time.monotonic()
            self._assert_live_market(slug)
            signer = self._signer()
            market = self._jupiter_market(slug, outcome)
            labels = (self.live_store.market_snapshot() or {}).get("tokens") or {}
            token_id = next((token for token, label in labels.items()
                             if label.lower() == outcome.lower()), None)
            available = self.rpc.token_balance(signer.address, USDC_MINT)
            amount = min(available, Decimal(amount_usd)).quantize(
                Decimal("0.01"), rounding=ROUND_FLOOR)
            if amount <= 0:
                raise ValueError("No available USDC remains for this order")
            if amount < self.minimum_order_usd:
                raise ValueError("Jupiter prediction orders require at least $5")
            fresh_market = self._assert_live_market(slug)
            fresh_quote = (fresh_market.get("quotes") or {}).get(outcome, {})
            if not fresh_quote.get("ready") or fresh_quote.get("ask") is None:
                raise ValueError("The latest executable price is unavailable")
            fresh_ask = Decimal(str(fresh_quote["ask"]))
            if minimum_entry_price is not None and fresh_ask <= minimum_entry_price:
                raise ValueError(
                    f"Current executable price must be above the {minimum_entry_price} entry floor")
            if (signal_ask is not None and maximum_adverse_price_move is not None
                    and signal_ask - fresh_ask > maximum_adverse_price_move):
                raise ValueError("Current executable price moved too far below the signal price")
            if fresh_ask > maximum_price:
                raise ValueError("Current executable price exceeds the strategy price limit")
            try:
                build = self.jupiter.create_buy(signer.address, market["marketId"], amount)
            except JupiterError as error:
                raise ValueError(f"Jupiter could not build the order: {error}") from error
            numbers = self._order_numbers(build)
            if not build.get("transaction") or not numbers["order_pubkey"]:
                raise ValueError("Jupiter returned no transaction to sign")
            # The order cannot fill above its encoded maximum price. Refuse to
            # sign when that bound, or the all-in cost with fees, breaks the
            # strategy limit; the candidate stays alive for a better price.
            if numbers["maximum_fill_price"] > Decimal(maximum_price):
                raise ValueError("Jupiter's maximum fill price exceeds the strategy price limit")
            if (maximum_all_in_price is not None and numbers["all_in_price"] is not None
                    and numbers["all_in_price"] > Decimal(maximum_all_in_price)):
                raise ValueError("The all-in cost per contract exceeds the strategy limit")
            if (minimum_entry_price is not None
                    and numbers["average_price"] <= minimum_entry_price):
                raise ValueError(
                    f"Jupiter's expected price must be above the {minimum_entry_price} entry floor")
            try:
                signed = signer.sign(build["transaction"])
            except UnsafeTransaction as error:
                self._audit("automatic_order_refused", run_id=run_id, slug=slug,
                            outcome=outcome, message=str(error))
                return {"ok": False, "code": "unsafe_transaction", "retryable": False,
                        "message": str(error)[:240], "token_id": token_id}
            order_pubkey = numbers["order_pubkey"]
            pre_submit_latency_ms = round((time.monotonic() - started) * 1000, 3)
            self._audit("automatic_order_submitted", order_id=order_pubkey, run_id=run_id,
                        slug=slug, outcome=outcome, market_id=market["marketId"],
                        amount_usd=str(amount), maximum_price=str(maximum_price),
                        maximum_fill_price=str(numbers["maximum_fill_price"]),
                        expected_price=str(numbers["average_price"]),
                        expected_fee=str(numbers["fee"]), preflight_ask=str(fresh_ask),
                        pre_submit_latency_ms=pre_submit_latency_ms)
            extra = {"automatic_order_id": order_pubkey, "token_id": token_id,
                     "requested_amount": str(amount), "maximum_price": str(maximum_price),
                     "maximum_fill_price": str(numbers["maximum_fill_price"]),
                     "preflight_ask": str(fresh_ask), "venue": self.venue,
                     "market_id": market["marketId"],
                     "position_pubkey": numbers["position_pubkey"]}
            try:
                submitted = self._submit(build, signed)
            except JupiterError as error:
                if error.status is not None and 400 <= error.status < 500 and error.status != 429:
                    # Jupiter rejected the request before sending it to Solana.
                    result = {**extra, "ok": False, "code": error.code or "rejected",
                              "retryable": True, "message": str(error)[:240]}
                    self._audit("automatic_order_result", order_id=order_pubkey,
                                run_id=run_id, slug=slug, response=result)
                    return result
                self._audit("automatic_order_error", order_id=order_pubkey, run_id=run_id,
                            slug=slug, message=str(error)[:240])
                raise AutomaticOrderSubmissionError(str(error)) from error
            except Exception as error:
                self._audit("automatic_order_error", order_id=order_pubkey, run_id=run_id,
                            slug=slug, error_type=type(error).__name__,
                            message=str(error)[:240])
                raise AutomaticOrderSubmissionError(str(error)) from error
            if not submitted["ok"]:
                result = {**extra, **submitted}
                self._audit("automatic_order_result", order_id=order_pubkey,
                            run_id=run_id, slug=slug, response=result)
                return result
            extra.update(signature=submitted["signature"],
                         explorer_url=explorer("tx", submitted["signature"]))
            status = self._wait_for_fill(order_pubkey, FILL_TIMEOUT_SECONDS)
            result = self._fill_result(order_pubkey, status, extra)
            result["total_latency_ms"] = round((time.monotonic() - started) * 1000, 3)
            self._audit("automatic_order_result", order_id=order_pubkey, run_id=run_id,
                        slug=slug, response=result)
            self.cached_at = 0
            return result

    # ---------------------------------------------------------------- manual

    def preview(self, *, action: Literal["BUY", "SELL"], slug: str,
                outcome: str | None = None, token_id: str | None = None,
                amount_usd: Decimal | None = None, shares: Decimal | None = None,
                slippage_bps: int = 100):
        with self.lock:
            market = self._assert_live_market(slug)
            labels = market.get("tokens") or {}
            signer = self._signer()
            if action == "BUY":
                if outcome is None or amount_usd is None or amount_usd <= 0:
                    raise ValueError("Choose Up or Down and enter a positive dollar amount")
                if amount_usd < self.minimum_order_usd:
                    raise ValueError("Jupiter prediction orders require at least $5")
                account = self.snapshot(force=True)
                if not account.get("connected"):
                    raise ValueError(account.get("error") or "The Solana wallet is not connected")
                if amount_usd > Decimal(str(account.get("balance_usdc") or 0)):
                    raise ValueError("Buy amount exceeds the available USDC balance")
                if not account.get("fee_balance_ready"):
                    raise ValueError("Add a little SOL to the wallet to pay Solana network fees")
                jupiter_market = self._jupiter_market(slug, outcome)
                build = self.jupiter.create_buy(signer.address, jupiter_market["marketId"],
                                                Decimal(amount_usd))
                numbers = self._order_numbers(build)
                quote = (market.get("quotes") or {}).get(outcome, {})
                if quote.get("ask") is not None:
                    limit = Decimal(str(quote["ask"])) * (1 + Decimal(slippage_bps) / 10_000)
                    if numbers["maximum_fill_price"] > limit:
                        raise ValueError("Jupiter's maximum fill price is above the reviewed slippage")
                estimated, estimated_shares = numbers["average_price"], numbers["contracts"]
                price_bound = numbers["maximum_fill_price"]
                requested = str(amount_usd)
                token_id = next((token for token, label in labels.items()
                                 if label.lower() == outcome.lower()), None)
            else:
                if shares is None or shares <= 0:
                    raise ValueError("Choose a current position and enter positive shares")
                account = self.snapshot(force=True)
                position = next((row for row in account["positions"]
                                 if token_id and (str(row.get("token_id")) == token_id
                                                  or row.get("position_pubkey") == token_id)), None)
                if position is None or shares > Decimal(str(position.get("size") or 0)):
                    raise ValueError("Sell shares exceed the current position")
                build = self.jupiter.create_sell(signer.address, position["position_pubkey"],
                                                 Decimal(shares))
                numbers = self._order_numbers(build)
                estimated = numbers["average_price"] or Decimal(str(position.get("current_price") or 0))
                estimated_shares = Decimal(shares)
                price_bound = numbers["minimum_sell_price"]
                requested = str(shares)
                outcome = position.get("outcome")
            now = self.clock()
            self.previews = {key: item for key, item in self.previews.items()
                             if not item["used"] and item["expires_at"] >= now}
            preview_id = uuid.uuid4().hex
            record = {
                "preview_id": preview_id, "action": action, "slug": slug,
                "outcome": outcome, "token_id": str(token_id), "requested": requested,
                "estimated_price": str(estimated), "estimated_shares": str(estimated_shares),
                "estimated_fee": str(numbers["fee"]), "price_bound": str(price_bound),
                "slippage_bps": slippage_bps, "created_at": now,
                "expires_at": now + PREVIEW_SECONDS, "used": False,
                "venue": self.venue, "build": build,
            }
            self.previews[preview_id] = record
            return {key: value for key, value in record.items()
                    if key not in ("token_id", "created_at", "used", "build")}

    def execute(self, preview_id: str):
        with self.lock:
            preview = self.previews.get(preview_id)
            if preview is None:
                raise ValueError("Order preview was not found")
            if preview["used"]:
                raise ValueError("This order preview has already been submitted")
            if self.clock() > preview["expires_at"]:
                raise ValueError("Order preview expired; review the current price again")
            self._assert_live_market(preview["slug"])
            preview["used"] = True  # one attempt only, including rejections
            build = preview["build"]
            order_pubkey = (build.get("order") or {}).get("orderPubkey")
            signed = self._signer().sign(build["transaction"])
            self._audit("order_submitted", preview_id=preview_id, action=preview["action"],
                        slug=preview["slug"], outcome=preview["outcome"],
                        requested=preview["requested"], price_bound=preview["price_bound"],
                        order_id=order_pubkey)
            try:
                submitted = self._submit(build, signed)
            except Exception as error:
                self._audit("order_error", preview_id=preview_id,
                            error_type=type(error).__name__, message=str(error)[:240])
                raise
            extra = {"venue": self.venue, "order_id": order_pubkey,
                     "signature": submitted.get("signature"),
                     "explorer_url": explorer("tx", submitted.get("signature"))}
            if not submitted["ok"]:
                result = {**extra, **submitted}
            else:
                status = self._wait_for_fill(order_pubkey, FILL_TIMEOUT_SECONDS)
                result = self._fill_result(order_pubkey, status, extra)
            self._audit("order_result", preview_id=preview_id, response=result)
            self.cached_at = 0
            return result
