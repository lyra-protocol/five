"""Minimal Solana JSON-RPC client for balances and claim transactions.

Point ``SOLANA_RPC_URL`` at a dedicated endpoint (for example a Helius or
OrbitFlare URL); the public endpoint works but is rate limited.
"""

from __future__ import annotations

import itertools
import time
from decimal import Decimal

import requests

PUBLIC_RPC = "https://api.mainnet-beta.solana.com"
LAMPORTS = Decimal(1_000_000_000)


class SolanaRpcError(RuntimeError):
    pass


class SolanaRpc:
    def __init__(self, url: str = PUBLIC_RPC, *, session=None, timeout: float = 8.0):
        self.url = url
        self.http = session or requests.Session()
        self.timeout = timeout
        self.ids = itertools.count(1)

    def close(self):
        if hasattr(self.http, "close"):
            self.http.close()

    def call(self, method: str, params: list):
        try:
            response = self.http.post(self.url, json={
                "jsonrpc": "2.0", "id": next(self.ids), "method": method,
                "params": params}, timeout=self.timeout)
        except requests.RequestException as error:
            raise SolanaRpcError(f"Solana RPC is unreachable: {error}") from error
        try:
            payload = response.json()
        except ValueError as error:
            raise SolanaRpcError(f"Solana RPC returned HTTP {response.status_code}") from error
        if payload.get("error"):
            error = payload["error"]
            raise SolanaRpcError(f"{method}: {error.get('message', error)}")
        return payload.get("result")

    def sol_balance(self, owner: str) -> Decimal:
        result = self.call("getBalance", [owner, {"commitment": "confirmed"}])
        return Decimal(int(result["value"])) / LAMPORTS

    def token_balance(self, owner: str, mint: str) -> Decimal:
        result = self.call("getTokenAccountsByOwner", [
            owner, {"mint": mint}, {"encoding": "jsonParsed", "commitment": "confirmed"}])
        total = Decimal(0)
        for account in result.get("value") or []:
            amount = account["account"]["data"]["parsed"]["info"]["tokenAmount"]
            total += Decimal(amount["amount"]) / (Decimal(10) ** int(amount["decimals"]))
        return total

    def send(self, signed_transaction: str) -> str:
        return self.call("sendTransaction", [signed_transaction, {
            "encoding": "base64", "preflightCommitment": "confirmed",
            "maxRetries": 5}])

    def simulate(self, transaction: str) -> dict:
        result = self.call("simulateTransaction", [transaction, {
            "encoding": "base64", "sigVerify": False,
            "replaceRecentBlockhash": True, "commitment": "confirmed"}])
        return result.get("value") or {}

    def wait_for_confirmation(self, signature: str, timeout_seconds: float = 30,
                              sleep=time.sleep) -> str | None:
        deadline = time.monotonic() + timeout_seconds
        while time.monotonic() < deadline:
            result = self.call("getSignatureStatuses", [[signature], {
                "searchTransactionHistory": False}])
            status = (result.get("value") or [None])[0]
            if status:
                if status.get("err"):
                    raise SolanaRpcError(f"transaction failed: {status['err']}")
                if status.get("confirmationStatus") in ("confirmed", "finalized"):
                    return status["confirmationStatus"]
            sleep(1)
        return None
