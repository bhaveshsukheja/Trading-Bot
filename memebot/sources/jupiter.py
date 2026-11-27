"""Jupiter swap aggregator: quotes and ready-to-sign swap transactions.

Endpoints and fields were checked against the live API on 2026-11-27:
/quote returns priceImpactPct as a FRACTION (0.12 means 12%), and /swap
returns a base64 transaction plus a `simulationError` field when Jupiter's own
simulation of it fails. Re-check them if Jupiter changes its API.
"""
import os

from ..http import get_json, post_json

SOL = "So11111111111111111111111111111111111111112"
USDC = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"


def _base(cfg):
    return cfg["live"]["jupiter_url"].rstrip("/")


def _headers():
    # The keyless lite-api.jup.ag needs no key. For api.jup.ag set
    # JUPITER_API_KEY; the header name is from Jupiter's docs as I recall them
    # and has not been tested here, so verify it if you use a key.
    key = os.environ.get("JUPITER_API_KEY", "").strip()
    return {"x-api-key": key} if key else None


def quote(cfg, input_mint, output_mint, amount_raw, slippage_bps):
    q = get_json(f"{_base(cfg)}/quote", headers=_headers(), params={
        "inputMint": input_mint,
        "outputMint": output_mint,
        "amount": int(amount_raw),
        "slippageBps": int(slippage_bps),
    })
    if "outAmount" not in q:
        raise ValueError(f"no route: {q}")
    return q


def sol_price_usd(cfg):
    q = quote(cfg, SOL, USDC, 10**9, 50)
    return int(q["outAmount"]) / 10**6


def swap_transaction(cfg, quote_response, user_pubkey):
    """Returns (base64 transaction, last valid block height)."""
    body = {
        "quoteResponse": quote_response,
        "userPublicKey": user_pubkey,
        "wrapAndUnwrapSol": True,
        "dynamicComputeUnitLimit": True,
        "prioritizationFeeLamports": {"priorityLevelWithMaxLamports": {
            "maxLamports": int(cfg["live"]["priority_fee_max_lamports"]),
            "priorityLevel": "high",
        }},
    }
    data = post_json(f"{_base(cfg)}/swap", body, headers=_headers())
    if data.get("simulationError"):
        raise ValueError(f"Jupiter simulation failed: {data['simulationError']}")
    return data["swapTransaction"], data.get("lastValidBlockHeight")
