"""Order execution: simulated (paper) or real swaps through Jupiter (live).

Live mode spends real money from the wallet whose key you provide. Every live
buy passes the hard caps in [live] before a transaction is built, and nothing
is sent while `dry_run = true`.
"""
import logging
import time
from dataclasses import dataclass

from . import db
from .solana import Rpc, RpcError, load_keypair, sign
from .sources import jupiter

log = logging.getLogger("memebot.executor")


class TradeError(Exception):
    """The trade was refused or failed; nothing (more) was spent."""


class DryRun(Exception):
    """Live dry run: the transaction was built, signed and simulated, not sent."""


@dataclass
class Fill:
    tokens: float   # base-token amount bought or sold
    usd: float      # USD spent (buy) or received (sell), after costs
    price: float    # effective USD price per token
    tx: str = ""    # transaction signature (live only)


# --- paper -----------------------------------------------------------------

class PaperExecutor:
    name = "paper"
    live = False

    def __init__(self, con, cfg):
        self.con = con
        self.costs = cfg["costs"]
        if db.kv_get(con, "cash") is None:
            db.kv_set(con, "cash", cfg["risk"]["starting_cash_usd"])

    def cash_usd(self):
        return db.kv_get(self.con, "cash")

    def guard_buy(self, usd, exposure_usd, day_loss_usd):
        pass

    @staticmethod
    def _impact(usd, liquidity_usd):
        # Constant-product pool: roughly trade size over one side of the pool.
        return usd / (liquidity_usd / 2) if liquidity_usd else 1.0

    def preview_buy(self, token, usd, price, liquidity_usd):
        impact = self._impact(usd, liquidity_usd)
        return {"impact": impact, "tokens": usd / (price * (1 + impact + self.costs["base_slippage_pct"]))}

    def buy(self, token, usd, price, liquidity_usd):
        usd = min(usd, self.cash_usd())
        if usd < 5:
            raise TradeError("not enough paper cash")
        fill = price * (1 + self._impact(usd, liquidity_usd) + self.costs["base_slippage_pct"])
        tokens = (usd * (1 - self.costs["fee_pct"]) - self.costs["network_fee_usd"]) / fill
        db.kv_set(self.con, "cash", self.cash_usd() - usd)
        return Fill(tokens, usd, fill)

    def sell(self, token, tokens, price, liquidity_usd, sell_all):
        gross = tokens * price
        fill = price * max(0.0, 1 - self._impact(gross, liquidity_usd) - self.costs["base_slippage_pct"])
        proceeds = max(0.0, tokens * fill * (1 - self.costs["fee_pct"]) - self.costs["network_fee_usd"])
        db.kv_set(self.con, "cash", self.cash_usd() + proceeds)
        return Fill(tokens, proceeds, fill)


# --- live ------------------------------------------------------------------

class LiveExecutor:
    live = True

    def __init__(self, cfg, keypair=None, rpc=None):
        self.cfg = cfg
        self.lc = cfg["live"]
        self.kp = keypair or load_keypair()
        if self.kp is None:
            raise TradeError("live mode needs SOLANA_PRIVATE_KEY or SOLANA_KEYPAIR_PATH")
        self.pubkey = str(self.kp.pubkey())
        self.rpc = rpc or Rpc()
        self.dry_run = bool(self.lc["dry_run"])
        self.name = "live-dry-run" if self.dry_run else "LIVE"
        self._price = (0.0, 0.0)   # (timestamp, SOL price)
        self._cash = (0.0, 0.0)

    # --- balances ---
    def sol_price(self):
        ts, px = self._price
        if time.time() - ts > 60:
            px = jupiter.sol_price_usd(self.cfg)
            self._price = (time.time(), px)
        return px

    def cash_usd(self):
        """USD value of the wallet's SOL, cached for 20 seconds."""
        ts, usd = self._cash
        if time.time() - ts > 20:
            usd = self.rpc.sol_balance(self.pubkey) / 1e9 * self.sol_price()
            self._cash = (time.time(), usd)
        return usd

    def _invalidate(self):
        self._cash = (0.0, 0.0)

    # --- guardrails ---
    def guard_buy(self, usd, exposure_usd, day_loss_usd):
        lc = self.lc
        if usd > lc["max_position_usd"] + 1e-9:
            raise TradeError(f"${usd:.2f} is above max_position_usd ${lc['max_position_usd']}")
        if exposure_usd + usd > lc["max_total_exposure_usd"] + 1e-9:
            raise TradeError(f"would put ${exposure_usd + usd:.2f} at risk, above "
                             f"max_total_exposure_usd ${lc['max_total_exposure_usd']}")
        if day_loss_usd >= lc["max_daily_loss_usd"]:
            raise TradeError(f"down ${day_loss_usd:.2f} today, at max_daily_loss_usd "
                             f"${lc['max_daily_loss_usd']}")

    # --- trading ---
    def preview_buy(self, token, usd, price, liquidity_usd):
        lamports = int(usd / self.sol_price() * 1e9)
        q = jupiter.quote(self.cfg, jupiter.SOL, token, lamports, self.lc["max_slippage_bps"])
        _, decimals = self.rpc.token_balance(self.pubkey, token)
        return {"impact": float(q.get("priceImpactPct") or 0),
                "tokens": int(q["outAmount"]) / 10**decimals,
                "route": " > ".join(r["swapInfo"].get("label", "?") for r in q.get("routePlan", []))}

    def _execute(self, q, what):
        tx_b64, last_valid = jupiter.swap_transaction(self.cfg, q, self.pubkey)
        signed, sig = sign(tx_b64, self.kp)
        if self.dry_run:
            sim = self.rpc.simulate(signed)
            if sim.get("err"):
                raise DryRun(f"{what}: simulation FAILED ({sim['err']}); nothing was sent")
            raise DryRun(f"{what}: simulation OK; nothing was sent (dry_run = true)")
        self.rpc.send(signed)
        log.info("sent %s: %s", what, sig)
        try:
            self.rpc.confirm(sig, last_valid, self.lc["confirm_timeout_seconds"])
            return sig, None
        except RpcError as e:
            return sig, e   # caller re-checks balances to see whether it landed

    def buy(self, token, usd, price, liquidity_usd):
        sol_px = self.sol_price()
        lamports = int(usd / sol_px * 1e9)
        reserve = int(self.lc["min_sol_reserve"] * 1e9)
        sol_before = self.rpc.sol_balance(self.pubkey)
        if sol_before - lamports < reserve:
            raise TradeError(f"wallet has {sol_before / 1e9:.4f} SOL; need "
                             f"{(lamports + reserve) / 1e9:.4f} including the fee reserve")
        q = jupiter.quote(self.cfg, jupiter.SOL, token, lamports, self.lc["max_slippage_bps"])
        impact = float(q.get("priceImpactPct") or 0)
        if impact > self.lc["max_price_impact_pct"]:
            raise TradeError(f"price impact {impact:.1%} is above max_price_impact_pct "
                             f"{self.lc['max_price_impact_pct']:.1%}")
        tok_before, decimals = self.rpc.token_balance(self.pubkey, token)
        sig, err = self._execute(q, f"buy ${usd:.2f} of {token}")
        self._invalidate()
        got = 0
        for _ in range(5):   # balances can lag confirmation by a moment
            got = self.rpc.token_balance(self.pubkey, token)[0] - tok_before
            if got > 0:
                break
            time.sleep(2)
        if got <= 0:
            raise TradeError(f"buy did not land ({err or 'no tokens received'}); tx {sig}")
        if err:
            log.warning("buy %s confirmed late but tokens arrived", sig)
        spent = (sol_before - self.rpc.sol_balance(self.pubkey)) / 1e9 * sol_px
        tokens = got / 10**decimals
        return Fill(tokens, spent, spent / tokens, sig)

    def sell(self, token, tokens, price, liquidity_usd, sell_all):
        held, decimals = self.rpc.token_balance(self.pubkey, token)
        raw = held if sell_all else min(held, int(tokens * 10**decimals))
        if raw <= 0:
            raise TradeError("wallet holds none of this token")
        # Exits are not blocked by price impact: getting out matters more than price.
        q = jupiter.quote(self.cfg, token, jupiter.SOL, raw, self.lc["exit_slippage_bps"])
        sol_px = self.sol_price()
        sol_before = self.rpc.sol_balance(self.pubkey)
        sig, err = self._execute(q, f"sell {raw / 10**decimals:,.2f} of {token}")
        self._invalidate()
        sold = 0
        for _ in range(5):
            sold = held - self.rpc.token_balance(self.pubkey, token)[0]
            if sold > 0:
                break
            time.sleep(2)
        if sold <= 0:
            raise TradeError(f"sell did not land ({err or 'balance unchanged'}); tx {sig}")
        received = max(0.0, (self.rpc.sol_balance(self.pubkey) - sol_before) / 1e9 * sol_px)
        sold_ui = sold / 10**decimals
        return Fill(sold_ui, received, received / sold_ui, sig)
