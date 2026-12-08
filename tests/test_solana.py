import base64
import json
import tempfile
import time
import unittest
from decimal import Decimal
from pathlib import Path

from solders.hash import Hash
from solders.instruction import AccountMeta, Instruction
from solders.keypair import Keypair
from solders.message import MessageV0
from solders.null_signer import NullSigner
from solders.pubkey import Pubkey
from solders.transaction import VersionedTransaction

from bot.account import AutomaticOrderSubmissionError
from bot.real import RealTrader
from bot.solana.account import JupiterAccount, SolanaConfiguration
from bot.solana.jupiter import JupiterError
from bot.solana.signer import (JUPITER_PREDICTION_PROGRAM, SolanaSigner,
                               UnsafeTransaction, inspect_transaction)

UNKNOWN_PROGRAM = "Stake11111111111111111111111111111111111111"


def jupiter_transaction(owner: Keypair, cosigner: Keypair,
                        program: str = JUPITER_PREDICTION_PROGRAM) -> str:
    """A v0 transaction shaped like Jupiter's: owner pays, Jupiter has co-signed."""
    instruction = Instruction(Pubkey.from_string(program), bytes([1, 2, 3]), [
        AccountMeta(owner.pubkey(), True, True),
        AccountMeta(cosigner.pubkey(), True, False)])
    message = MessageV0.try_compile(owner.pubkey(), [instruction], [], Hash.default())
    transaction = VersionedTransaction(message, [NullSigner(owner.pubkey()), cosigner])
    return base64.b64encode(bytes(transaction)).decode()


class LiveStore:
    def __init__(self, slug):
        self.market = {
            "slug": slug, "tokens": {"tok-up": "Up", "tok-down": "Down"},
            "quotes": {
                "Up": {"ready": True, "bid": ".80", "ask": ".81", "ask_size": "100",
                       "connection_age_ms": 0},
                "Down": {"ready": True, "bid": ".18", "ask": ".19", "ask_size": "100",
                         "connection_age_ms": 0}},
            "remaining_seconds": 60, "received_ms": int(time.time() * 1000),
            "accepting_orders": True, "closed": False}

    def market_snapshot(self):
        self.market["received_ms"] = int(time.time() * 1000)
        return dict(self.market)


class Rpc:
    def __init__(self, usdc="20", sol="0.05"):
        self.usdc, self.sol, self.sent = Decimal(usdc), Decimal(sol), []

    def token_balance(self, owner, mint):
        return self.usdc

    def sol_balance(self, owner):
        return self.sol

    def send(self, transaction):
        self.sent.append(transaction)
        return f"claim-{len(self.sent)}"

    def close(self):
        pass


class Jupiter:
    def __init__(self, owner, cosigner, *, max_buy="810000", status="filled",
                 execute_error=None, program=JUPITER_PREDICTION_PROGRAM):
        self.owner, self.cosigner, self.program = owner, cosigner, program
        self.max_buy, self.status, self.execute_error = max_buy, status, execute_error
        self.builds, self.executed, self.claims, self.position_rows = [], [], [], []

    def event_for_slug(self, slug):
        return {"eventId": "POLY-1", "metadata": {"slug": slug}, "markets": [
            {"marketId": "POLY-1-0", "title": "Up", "status": "open"},
            {"marketId": "POLY-1-1", "title": "Down", "status": "open"}]}

    def create_buy(self, owner, market_id, amount):
        self.builds.append((market_id, amount))
        return {"transaction": jupiter_transaction(self.owner, self.cosigner, self.program),
                "execution": {"context": {"order": "Order1"}},
                "order": {"orderPubkey": "Order1", "positionPubkey": "Position1",
                          "contractsDecimal": "6.0",
                          "orderCostUsd": str(int(amount * 1_000_000)),
                          "estimatedTotalFeeUsd": "181000",
                          "newAvgPriceUsd": "800000", "maxBuyPriceUsd": self.max_buy}}

    def execute(self, signed, context):
        self.executed.append((signed, context))
        if self.execute_error:
            raise self.execute_error
        return {"status": "Success", "signature": "OrderSignature", "error": None}

    def order_status(self, order_pubkey):
        if self.status != "filled":
            return {"status": self.status, "history": []}
        return {"status": "filled", "history": [
            {"eventType": "order_created", "signature": "OrderSignature"},
            {"eventType": "order_filled", "signature": "FillSignature",
             "fillInfo": {"filledContractsDecimal": "6.1", "avgFillPriceUsd": "790000",
                          "totalCostUsd": "4819000", "feeUsd": "181000"}}]}

    def positions(self, owner):
        return self.position_rows

    def build_claim(self, owner, position_pubkey):
        self.claims.append(position_pubkey)
        return {"transaction": jupiter_transaction(self.owner, self.cosigner)}

    def close(self):
        pass


class SignerTests(unittest.TestCase):
    def test_adds_the_owner_signature_and_keeps_jupiters(self):
        owner, cosigner = Keypair(), Keypair()
        unsigned = jupiter_transaction(owner, cosigner)
        details = inspect_transaction(unsigned)
        self.assertEqual(details["fee_payer"], str(owner.pubkey()))
        self.assertEqual(details["already_signed"],
                         {str(owner.pubkey()): False, str(cosigner.pubkey()): True})
        signed = SolanaSigner(owner).sign(unsigned)
        transaction = VersionedTransaction.from_bytes(base64.b64decode(signed))
        self.assertEqual(transaction.verify_with_results(), [True, True])

    def test_refuses_an_unexpected_program(self):
        owner, cosigner = Keypair(), Keypair()
        with self.assertRaises(UnsafeTransaction):
            SolanaSigner(owner).sign(jupiter_transaction(owner, cosigner, UNKNOWN_PROGRAM))

    def test_refuses_a_transaction_this_wallet_need_not_sign(self):
        owner, cosigner = Keypair(), Keypair()
        with self.assertRaises(UnsafeTransaction):
            SolanaSigner(Keypair()).sign(jupiter_transaction(owner, cosigner))

    def test_reads_base58_and_keygen_json_secrets(self):
        keypair = Keypair()
        self.assertEqual(SolanaSigner.from_secret(str(keypair)).address, str(keypair.pubkey()))
        as_json = json.dumps(list(bytes(keypair)))
        self.assertEqual(SolanaSigner.from_secret(as_json).address, str(keypair.pubkey()))


class JupiterAccountTests(unittest.TestCase):
    slug = "btc-updown-5m-1796754000"

    def account(self, folder, **jupiter_options):
        owner, cosigner = Keypair(), Keypair()
        jupiter = Jupiter(owner, cosigner, **jupiter_options)
        rpc = Rpc()
        account = JupiterAccount(
            Path(folder), LiveStore(self.slug),
            configuration=SolanaConfiguration(None, None, "http://rpc", None),
            signer=SolanaSigner(owner), jupiter=jupiter, rpc=rpc, sleep=lambda _: None)
        return account, jupiter, rpc, owner

    def buy(self, account, **overrides):
        order = dict(run_id="run", slug=self.slug, outcome="Up", amount_usd=Decimal("5"),
                     maximum_price=Decimal(".85"))
        order.update(overrides)
        return account.automatic_buy(**order)

    def test_signs_submits_and_reports_the_actual_fill(self):
        with tempfile.TemporaryDirectory() as folder:
            account, jupiter, _, owner = self.account(folder)
            result = self.buy(account)
            self.assertTrue(result["ok"])
            self.assertEqual(result["status"], "matched")
            self.assertEqual(result["making_amount"], "4.819")
            self.assertEqual(result["taking_amount"], "6.1")
            self.assertEqual(result["fee_usd"], "0.181")
            self.assertEqual(result["token_id"], "tok-up")
            self.assertEqual(result["signature"], "OrderSignature")
            self.assertEqual(result["fill_signature"], "FillSignature")
            self.assertEqual(jupiter.builds, [("POLY-1-0", Decimal("5.00"))])
            signed, context = jupiter.executed[0]
            self.assertEqual(context, {"order": "Order1"})
            transaction = VersionedTransaction.from_bytes(base64.b64decode(signed))
            self.assertEqual(transaction.verify_with_results(), [True, True])
            audit = [json.loads(line)["event"] for line in
                     (Path(folder) / "real-trading" / "solana-orders.jsonl").read_text().splitlines()]
            self.assertEqual(audit, ["automatic_order_submitted", "automatic_order_result"])

    def test_refuses_to_sign_when_the_fill_bound_breaks_the_strategy_limit(self):
        with tempfile.TemporaryDirectory() as folder:
            account, jupiter, _, _ = self.account(folder, max_buy="900000")
            with self.assertRaises(ValueError):
                self.buy(account)
            self.assertEqual(jupiter.executed, [])

    def test_refuses_when_the_all_in_cost_breaks_the_strategy_limit(self):
        with tempfile.TemporaryDirectory() as folder:
            account, jupiter, _, _ = self.account(folder)
            with self.assertRaises(ValueError):
                self.buy(account, maximum_all_in_price=Decimal(".80"))
            self.assertEqual(jupiter.executed, [])

    def test_enforces_jupiters_five_dollar_minimum(self):
        with tempfile.TemporaryDirectory() as folder:
            account, jupiter, _, _ = self.account(folder)
            with self.assertRaises(ValueError):
                self.buy(account, amount_usd=Decimal("4.99"))
            self.assertEqual(jupiter.builds, [])

    def test_refuses_an_order_above_the_live_ask_limit_before_building(self):
        with tempfile.TemporaryDirectory() as folder:
            account, jupiter, _, _ = self.account(folder)
            with self.assertRaises(ValueError):
                self.buy(account, maximum_price=Decimal(".80"))
            self.assertEqual(jupiter.builds, [])

    def test_a_refunded_order_is_a_retryable_no_fill(self):
        with tempfile.TemporaryDirectory() as folder:
            account, _, _, _ = self.account(folder, status="failed")
            result = self.buy(account)
            self.assertFalse(result["ok"])
            self.assertEqual(result["code"], "fok_not_filled")
            self.assertTrue(result["retryable"])

    def test_a_slow_keeper_leaves_the_order_pending_for_reconciliation(self):
        with tempfile.TemporaryDirectory() as folder:
            account, jupiter, _, _ = self.account(folder, status="created")
            account.sleep = lambda _: None
            import bot.solana.account as module
            original = module.FILL_TIMEOUT_SECONDS
            module.FILL_TIMEOUT_SECONDS = 0
            try:
                result = self.buy(account)
            finally:
                module.FILL_TIMEOUT_SECONDS = original
            self.assertTrue(result["ok"])
            self.assertEqual(result["status"], "delayed")
            jupiter.status = "filled"
            confirmed = account.confirm_automatic_order("Order1", "tok-up")
            self.assertEqual(confirmed["taking_amount"], "6.1")

    def test_an_unanswered_submission_is_never_retried(self):
        with tempfile.TemporaryDirectory() as folder:
            account, _, _, _ = self.account(
                folder, execute_error=JupiterError("timeout", retryable=True))
            with self.assertRaises(AutomaticOrderSubmissionError):
                self.buy(account)

    def test_a_rejected_submission_is_reported_not_uncertain(self):
        with tempfile.TemporaryDirectory() as folder:
            account, _, _, _ = self.account(
                folder, execute_error=JupiterError("bad", status=400, code="simulation_failed"))
            result = self.buy(account)
            self.assertFalse(result["ok"])
            self.assertEqual(result["code"], "simulation_failed")

    def test_maps_positions_and_collects_winnings_once(self):
        start = 1796753700
        won = {"pubkey": "PosWon", "marketId": "POLY-2-0", "contractsDecimal": "10",
               "avgPriceUsd": "600000", "totalCostUsd": "6000000", "feesPaidUsd": "100000",
               "markPriceUsd": "990000", "claimable": True, "claimed": False,
               "payoutUsd": "10000000",
               "eventMetadata": {"beginAt": str(start), "tags": ["crypto", "5m"],
                                 "subcategory": "btc", "title": "Bitcoin Up or Down"},
               "marketMetadata": {"title": "Up", "result": "yes", "closeTime": start + 300}}
        lost = {**won, "pubkey": "PosLost", "claimable": False, "payoutUsd": "0",
                "marketMetadata": {"title": "Down", "result": "no", "closeTime": start + 300}}
        with tempfile.TemporaryDirectory() as folder:
            account, jupiter, rpc, owner = self.account(folder)
            jupiter.position_rows = [won, lost]
            snapshot = account.snapshot(force=True)
            self.assertTrue(snapshot["connected"])
            self.assertEqual(snapshot["venue"], "solana")
            self.assertEqual(snapshot["wallet"], str(owner.pubkey()))
            rows = {row["position_pubkey"]: row for row in snapshot["positions"]}
            self.assertEqual(rows["PosWon"]["slug"], f"btc-updown-5m-{start}")
            self.assertEqual(rows["PosWon"]["outcome"], "Up")
            self.assertEqual(rows["PosWon"]["current_price"], "1")
            self.assertTrue(rows["PosWon"]["redeemable"])
            self.assertEqual(rows["PosLost"]["current_price"], "0")
            self.assertEqual(jupiter.claims, ["PosWon"])
            self.assertEqual(len(rpc.sent), 1)
            account.snapshot(force=True)
            self.assertEqual(jupiter.claims, ["PosWon"])


class RealTraderVenueTests(unittest.TestCase):
    def test_uses_the_venue_minimum_and_the_reported_fee(self):
        class Account:
            minimum_order_usd = Decimal("5")

            @staticmethod
            def snapshot(force=False):
                return {"connected": True, "balance_usdc": "100", "positions": []}

        now_ms = time.time_ns() // 1_000_000
        start = now_ms // 1000 - 180
        with tempfile.TemporaryDirectory() as folder:
            data = Path(folder)
            (data / "round-history.jsonl").write_text("")
            trader = RealTrader(data, Account(), 100, minimum_edge=0)
            self.assertEqual(trader.minimum_order_usd, 5.0)
            row = {
                "slug": f"btc-updown-5m-{start}", "start": start, "decision_ms": now_ms,
                "direction": "Up", "fee_rate": .07,
                "agreement": {"movement": "Up", "market": "Up"}, "warnings": [],
                "components": {"settlement": {"spot_gap_bps": 6, "twap_gap_bps": 6,
                                              "remaining_seconds": 120},
                               "movement": {"volatility_120": .01, "regime": "steady_up"}},
                "quotes": {"Up": {"ask": ".80"}}}
            trader.add_signal(row)
            candidate = trader.candidates[row["slug"]]
            trader._record_confirmed_fill(candidate, {
                "making_amount": "4.819", "taking_amount": "6.1", "fee_usd": "0.181",
                "signature": "OrderSignature", "fill_signature": "FillSignature"},
                now_ms, 100.0, 5.0, .8)
            fill = trader.positions[row["slug"]]["fill"]
            self.assertAlmostEqual(fill["fee"], 0.181)
            self.assertAlmostEqual(fill["cost"], 5.0)
            trader.close()


if __name__ == "__main__":
    unittest.main()
