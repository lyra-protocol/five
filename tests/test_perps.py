import json
import math
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import bot.perps.desk as desk_module
from bot.perps.desk import CADENCE_MS, PerpsDesk, estimate_cost, origin_at
from bot.perps.model import HOUR, load_assessment, load_model, point_at, predict
from bot.perps.phoenix import fill_price

FIXTURE = json.loads((Path(__file__).parent / "fixtures" / "perps-parity.json").read_text())
ORIGIN = origin_at(1_796_760_000_000)


def close(a, b, tolerance=1e-9):
    return math.isclose(a, b, rel_tol=tolerance, abs_tol=1e-15)


class ModelPortTests(unittest.TestCase):
    def test_matches_lyras_typescript_on_the_same_phoenix_candles(self):
        point = point_at(FIXTURE["candles"])
        expected = FIXTURE["typescript"]
        for ours, theirs in zip(point["features"], expected["features"]):
            # BTC's momentum relative to itself is zero up to rounding noise.
            self.assertTrue(math.isclose(ours, theirs, rel_tol=1e-9, abs_tol=1e-10), (ours, theirs))
        self.assertEqual(point["at"], expected["at"])
        forecast = predict(load_model(), point)
        for key in ("expectedReturn", "meanStandardError", "predictiveSigma",
                    "empiricalPositiveFraction"):
            self.assertTrue(close(forecast[key], expected["forecast"][key]), key)
        self.assertEqual(forecast["supported"], expected["forecast"]["supported"])

    def test_refuses_a_gapped_prefix(self):
        candles = [dict(c) for c in FIXTURE["candles"]]
        candles[10]["t"] += HOUR
        with self.assertRaises(ValueError):
            point_at(candles)

    def test_reports_the_failed_historical_screen(self):
        assessment = load_assessment()
        self.assertEqual(assessment["status"], "HISTORICAL_SCREEN_FAILED_DO_NOT_DEPLOY")
        self.assertFalse(assessment["qualified"])
        self.assertIn("positiveAfterModeledCosts", assessment["failed_gates"])


def shifted_candles(last_open):
    rows = FIXTURE["candles"]
    offset = last_open - rows[-1]["t"]
    return [{"t": r["t"] + offset, "o": float(r["o"]), "h": float(r["h"]),
             "l": float(r["l"]), "c": float(r["c"]), "v": float(r["v"]), "n": r["n"]}
            for r in rows]


class Phoenix:
    def __init__(self):
        self.mark = 47005.0
        self.bids = [(47000.0, 1.0), (46990.0, 5.0)]
        self.asks = [(47010.0, 1.0), (47020.0, 5.0)]
        self.funding_points = []
        self.publish_candles = True

    def market(self, symbol):
        return {"symbol": symbol, "taker_fee": 0.00035, "maker_fee": 0.00005,
                "size_decimals": 4, "market_pubkey": "AXFz1MuzMUBHi5UKJuK3FDCQ73o3rSzubGU2mPr4LLU7"}

    def completed_candles(self, symbol, now, count):
        if not self.publish_candles:
            return shifted_candles(now - 2 * HOUR)[-count:]
        return shifted_candles(now - HOUR)[-count:]

    def orderbook(self, symbol):
        return {"bids": list(self.bids), "asks": list(self.asks)}

    def mark_price(self, symbol):
        return self.mark

    def funding(self, symbol):
        return list(self.funding_points)

    def close(self):
        pass


def confident(direction=1):
    def forecast(model, point):
        return {"asset": "BTC", "at": point["at"], "expectedReturn": 0.02 * direction,
                "meanStandardError": 0.001, "predictiveSigma": 0.01,
                "empiricalPositiveFraction": 0.6, "supported": True, "refusal": None}
    return forecast


class DeskTests(unittest.TestCase):
    def desk(self, folder, phoenix=None):
        return PerpsDesk(Path(folder), client=phoenix or Phoenix(), equity_usd=1000,
                         clock=lambda: ORIGIN)

    def events(self, folder):
        return [json.loads(line)["event"] for line in
                (Path(folder) / "perps" / "journal.jsonl").read_text().splitlines()]

    def test_the_real_model_waits_when_costs_and_uncertainty_eat_the_estimate(self):
        with tempfile.TemporaryDirectory() as folder:
            desk = self.desk(folder)
            desk.step(ORIGIN + 5_000)
            state = desk.public(ORIGIN + 5_000)
            decision = state["decisions"][0]
            self.assertEqual(decision["status"], "WAIT")
            self.assertEqual(decision["reason"], "NO_NET_EDGE_AFTER_UNCERTAINTY_AND_COSTS")
            self.assertLess(decision["net_edge"], 0)
            self.assertIn("no edge left", decision["insight"]["decision"])
            self.assertIsNone(state["pending"])
            self.assertFalse(state["orders_enabled"])
            self.assertTrue(state["schedule"]["decided_current"])
            desk.step(ORIGIN + 20_000)
            self.assertEqual(len(desk.public(ORIGIN + 20_000)["decisions"]), 1)

    def test_a_planned_trade_enters_pays_funding_and_exits_on_the_book(self):
        phoenix = Phoenix()
        with tempfile.TemporaryDirectory() as folder, \
                mock.patch.object(desk_module, "predict", confident(1)):
            desk = self.desk(folder, phoenix)
            desk.step(ORIGIN + 5_000)
            self.assertEqual(desk.public(ORIGIN + 5_000)["decisions"][0]["status"], "PLANNED")
            entry_at = ORIGIN + HOUR
            desk.step(entry_at + 1_000)
            position = desk.public(entry_at + 1_000)["position"]
            self.assertEqual(position["side"], "long")
            quantity = position["quantity"]
            self.assertAlmostEqual(quantity, 0.0053)  # $250 at the reserve price, floored
            self.assertAlmostEqual(position["entry_price"], 47010.0)
            phoenix.funding_points = [{"at": entry_at + HOUR, "per_unit": 0.6, "mark": 47000.0}]
            desk.step(entry_at + HOUR + 5_000)
            phoenix.bids = [(47500.0, 1.0)]
            phoenix.asks = [(47510.0, 1.0)]
            phoenix.mark = 47505.0
            desk.step(ORIGIN + CADENCE_MS + 1_000)
            state = desk.public(ORIGIN + CADENCE_MS + 1_000)
            trade = state["trades"][0]
            self.assertEqual(trade["exit_reason"], "PLANNED_EXIT")
            gross = (47500.0 - 47010.0) * quantity
            fees = (47010.0 + 47500.0) * quantity * 0.00035
            funding = 0.6 * quantity
            self.assertAlmostEqual(trade["gross_usd"], gross)
            self.assertAlmostEqual(trade["fees_usd"], fees)
            self.assertAlmostEqual(trade["funding_usd"], funding)
            self.assertAlmostEqual(trade["net_usd"], gross - fees - funding)
            self.assertAlmostEqual(state["account"]["cash_usd"], 1000 + gross - fees - funding)
            self.assertIsNone(state["position"])
            trading = [e for e in self.events(folder) if e.startswith("paper_")]
            self.assertEqual(trading, ["paper_entry", "paper_funding", "paper_exit"])

    def test_a_short_hits_its_two_percent_stop_on_the_mark(self):
        phoenix = Phoenix()
        with tempfile.TemporaryDirectory() as folder, \
                mock.patch.object(desk_module, "predict", confident(-1)):
            desk = self.desk(folder, phoenix)
            desk.step(ORIGIN + 5_000)
            desk.step(ORIGIN + HOUR + 1_000)
            position = desk.public(ORIGIN + HOUR + 1_000)["position"]
            self.assertEqual(position["side"], "short")
            self.assertAlmostEqual(position["stop_price"], 47000.0 * 1.02)
            phoenix.mark = 48000.0
            phoenix.bids = [(47990.0, 1.0)]
            phoenix.asks = [(48010.0, 1.0)]
            desk.step(ORIGIN + 2 * HOUR)
            trade = desk.public(ORIGIN + 2 * HOUR)["trades"][0]
            self.assertEqual(trade["exit_reason"], "STOP_LOSS")
            self.assertLess(trade["net_usd"], 0)

    def test_a_late_entry_is_cancelled_not_chased(self):
        with tempfile.TemporaryDirectory() as folder, \
                mock.patch.object(desk_module, "predict", confident(1)):
            desk = self.desk(folder)
            desk.step(ORIGIN + 5_000)
            desk.step(ORIGIN + HOUR + 10 * 60_000)
            state = desk.public(ORIGIN + HOUR + 10 * 60_000)
            self.assertIsNone(state["position"])
            self.assertIsNone(state["pending"])
            self.assertIn("entry_cancelled", self.events(folder))

    def test_late_candles_retry_then_wait(self):
        phoenix = Phoenix()
        phoenix.publish_candles = False
        with tempfile.TemporaryDirectory() as folder:
            desk = self.desk(folder, phoenix)
            desk.step(ORIGIN + 5_000)
            self.assertEqual(desk.public(ORIGIN + 5_000)["decisions"], [])
            desk.step(ORIGIN + 180_000)
            decision = desk.public(ORIGIN + 180_000)["decisions"][0]
            self.assertEqual(decision["status"], "WAIT")
            self.assertEqual(decision["reason"], "CANDLES_NOT_PUBLISHED_IN_TIME")
            self.assertEqual(decision["insight"]["title"], "No forecast this round.")

    def test_an_open_paper_position_survives_a_restart(self):
        with tempfile.TemporaryDirectory() as folder, \
                mock.patch.object(desk_module, "predict", confident(1)):
            desk = self.desk(folder)
            desk.step(ORIGIN + 5_000)
            desk.step(ORIGIN + HOUR + 1_000)
            restarted = self.desk(folder)
            self.assertEqual(restarted.public(ORIGIN + HOUR + 2_000)["position"]["side"], "long")
            restarted.step(ORIGIN + CADENCE_MS + 1_000)
            self.assertEqual(restarted.public(ORIGIN + CADENCE_MS + 1_000)["account"]["trades"], 1)


class CostTests(unittest.TestCase):
    def test_walks_the_book_and_refuses_thin_depth(self):
        book = {"bids": [(100.0, 1.0)], "asks": [(101.0, 0.5), (102.0, 0.5)]}
        self.assertAlmostEqual(fill_price(book["asks"], 1.0), 101.5)
        self.assertIsNone(fill_price(book["asks"], 2.0))
        self.assertIsNone(estimate_cost(book, 0.0, "long", 5000, 0.00035, 4))

    def test_round_trip_includes_fees_spread_and_funding_reserve(self):
        book = {"bids": [(47000.0, 10.0)], "asks": [(47010.0, 10.0)]}
        cost = estimate_cost(book, 1e-5, "long", 250, 0.00035, 4)
        expected = ((2.1 * 3.5 + 6 + 10) / 10_000 + 10 / 47000 + 5 * 1e-5 * 2 * 1.1)
        self.assertAlmostEqual(cost["round_trip_fraction"], expected)


if __name__ == "__main__":
    unittest.main()
