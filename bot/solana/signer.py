"""Local Solana signing for Jupiter prediction transactions.

The secret key is loaded into this process and never sent anywhere. Before a
transaction is signed, every program it invokes is checked against an
allow-list, so a changed or compromised API response cannot make Five sign an
unrelated transfer.
"""

from __future__ import annotations

import base64
import json
import os
from pathlib import Path

from solders.keypair import Keypair
from solders.message import to_bytes_versioned
from solders.transaction import VersionedTransaction

# Jupiter Prediction program (orders, positions and claims).
JUPITER_PREDICTION_PROGRAM = "3ZZuTbwC6aJbvteyVxXUS7gtFYdf7AuXeitx6VyvjvUp"
# Jupiter's swap program; a buy routes the USDC deposit through it.
JUPITER_SWAP_PROGRAM = "JUP6LkbZbjS1jKKwapdHNy74zcZ3tLUZoi5QNyVTaV4"

ALLOWED_PROGRAMS = frozenset({
    JUPITER_PREDICTION_PROGRAM,
    JUPITER_SWAP_PROGRAM,
    "ComputeBudget111111111111111111111111111111",
    "11111111111111111111111111111111",
    "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA",
    "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb",
    "ATokenGPvbdGVxr1b2hvZbsiqW5xWH25efTNsLJA8knL",
    "MemoSq4gqABAXKb96qnH8TysNcWxMyWCqXgDLGmfcHr",
    "Memo1UhkJRfHyvLMcVucJwxXeuD728EqVDDwQDxFMNo",
})


class UnsafeTransaction(ValueError):
    """The transaction was not signed because it failed a safety check."""


def inspect_transaction(transaction_b64: str) -> dict:
    """Decode a base64 transaction into its signers and invoked programs."""
    transaction = VersionedTransaction.from_bytes(base64.b64decode(transaction_b64))
    message = transaction.message
    keys = list(message.account_keys)
    required = message.header.num_required_signatures
    programs = sorted({str(keys[instruction.program_id_index])
                       for instruction in message.instructions})
    signers = [str(key) for key in keys[:required]]
    signed = [bool(bytes(signature).strip(b"\x00"))
              for signature in transaction.signatures]
    return {
        "fee_payer": signers[0] if signers else None,
        "signers": signers,
        "already_signed": dict(zip(signers, signed)),
        "programs": programs,
        "size": len(base64.b64decode(transaction_b64)),
    }


class SolanaSigner:
    """Signs only the transactions this wallet must sign, after checking them."""

    def __init__(self, keypair: Keypair):
        self.keypair = keypair

    @property
    def address(self) -> str:
        return str(self.keypair.pubkey())

    @classmethod
    def from_secret(cls, secret: str) -> "SolanaSigner":
        """Accept a base58 secret key or a solana-keygen JSON byte array."""
        value = secret.strip()
        if value.startswith("["):
            return cls(Keypair.from_bytes(bytes(json.loads(value))))
        return cls(Keypair.from_base58_string(value))

    @classmethod
    def from_file(cls, path: str | os.PathLike) -> "SolanaSigner":
        return cls.from_secret(Path(path).expanduser().read_text())

    def sign(self, transaction_b64: str,
             allowed_programs: frozenset[str] = ALLOWED_PROGRAMS) -> str:
        """Add this wallet's signature to a partially signed transaction."""
        details = inspect_transaction(transaction_b64)
        unknown = [program for program in details["programs"]
                   if program not in allowed_programs]
        if unknown:
            raise UnsafeTransaction(
                "Refusing to sign: the transaction calls unexpected programs "
                + ", ".join(unknown))
        if self.address not in details["signers"]:
            raise UnsafeTransaction(
                "Refusing to sign: this wallet is not a required signer")
        transaction = VersionedTransaction.from_bytes(base64.b64decode(transaction_b64))
        message = transaction.message
        index = details["signers"].index(self.address)
        signatures = list(transaction.signatures)
        signatures[index] = self.keypair.sign_message(to_bytes_versioned(message))
        signed = VersionedTransaction.populate(message, signatures)
        return base64.b64encode(bytes(signed)).decode()
