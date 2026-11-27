"""Minimal Solana JSON-RPC client and local key handling.

The private key is read from the environment, kept in memory only, and never
logged, written to disk, or sent anywhere: transactions are signed locally.
"""
import base64
import json
import os
import time

from solders.keypair import Keypair
from solders.transaction import VersionedTransaction

from .http import post_json

DEFAULT_RPC = "https://api.mainnet-beta.solana.com"


class RpcError(Exception):
    pass


def load_keypair():
    """From SOLANA_PRIVATE_KEY (base58, as Phantom/Solflare export it) or
    SOLANA_KEYPAIR_PATH (a solana-keygen JSON file). None if neither is set."""
    secret = os.environ.get("SOLANA_PRIVATE_KEY", "").strip()
    if secret:
        return Keypair.from_base58_string(secret)
    path = os.environ.get("SOLANA_KEYPAIR_PATH", "").strip()
    if path:
        with open(os.path.expanduser(path)) as f:
            return Keypair.from_bytes(bytes(json.load(f)))
    return None


class Rpc:
    def __init__(self, url=None):
        self.url = url or os.environ.get("SOLANA_RPC_URL", "").strip() or DEFAULT_RPC

    def call(self, method, params):
        data = post_json(self.url, {"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
        if "error" in data:
            raise RpcError(f"{method}: {data['error']}")
        return data["result"]

    def sol_balance(self, pubkey):
        """Lamports."""
        return self.call("getBalance", [pubkey, {"commitment": "confirmed"}])["value"]

    def token_balance(self, owner, mint):
        """(raw amount, decimals) summed over the owner's accounts for a mint."""
        res = self.call("getTokenAccountsByOwner", [
            owner, {"mint": mint}, {"encoding": "jsonParsed", "commitment": "confirmed"}])
        raw, decimals = 0, None
        for acc in res["value"]:
            amt = acc["account"]["data"]["parsed"]["info"]["tokenAmount"]
            raw += int(amt["amount"])
            decimals = amt["decimals"]
        if decimals is None:
            decimals = self.mint_decimals(mint)
        return raw, decimals

    def mint_decimals(self, mint):
        res = self.call("getAccountInfo", [mint, {"encoding": "jsonParsed"}])
        return res["value"]["data"]["parsed"]["info"]["decimals"]

    def block_height(self):
        return self.call("getBlockHeight", [{"commitment": "confirmed"}])

    def simulate(self, tx_b64):
        return self.call("simulateTransaction", [
            tx_b64, {"encoding": "base64", "sigVerify": True, "commitment": "processed"}])["value"]

    def send(self, tx_b64):
        return self.call("sendTransaction", [
            tx_b64, {"encoding": "base64", "skipPreflight": False,
                     "preflightCommitment": "processed", "maxRetries": 3}])

    def confirm(self, signature, last_valid_height, timeout):
        """Wait until confirmed. Raises RpcError if it failed or expired."""
        deadline = time.time() + timeout
        while time.time() < deadline:
            st = self.call("getSignatureStatuses", [[signature]])["value"][0]
            if st:
                if st.get("err"):
                    raise RpcError(f"transaction failed on-chain: {st['err']}")
                if st.get("confirmationStatus") in ("confirmed", "finalized"):
                    return
            if last_valid_height and self.block_height() > last_valid_height:
                raise RpcError("transaction expired before it was confirmed")
            time.sleep(2)
        # Unknown outcome: it may still land. The caller must re-check balances.
        raise RpcError(f"not confirmed within {timeout}s; check {signature} on an explorer")


def sign(tx_b64, keypair):
    raw = VersionedTransaction.from_bytes(base64.b64decode(tx_b64))
    signed = VersionedTransaction(raw.message, [keypair])
    return base64.b64encode(bytes(signed)).decode(), str(signed.signatures[0])
