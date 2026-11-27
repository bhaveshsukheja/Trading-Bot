"""The trading loop: manage open positions, discover and score tokens, enter.

Used both by `python -m memebot run` (headless) and by the terminal.
"""
import logging
import threading
import time

from . import db, strategy, ta, wallets
from .executor import DryRun, LiveExecutor, TradeError
from .http import HttpError
from .portfolio import Portfolio
from .solana import RpcError
from .sources import dexscreener, geckoterminal, rugcheck, x

log = logging.getLogger("memebot")

FETCH_ERRORS = (HttpError, RpcError, KeyError, ValueError, TypeError)


def attempt(what, fn, *args):
    """Run a data fetch; log and return None on failure so one bad API call
    never stops the cycle."""
    try:
        return fn(*args)
    except FETCH_ERRORS as e:
        log.warning("%s failed: %s", what, e)
        return None


def open_portfolio(cfg, live_executor=None):
    """A Portfolio on its own SQLite connection (one per thread). Live trades
    are kept in a separate database so paper and real money never mix."""
    if live_executor is None:
        return Portfolio(db.connect(cfg["general"]["db_path"]), cfg)
    return Portfolio(db.connect(cfg["live"]["db_path"]), cfg, live_executor)


def make_live_executor(cfg):
    if not cfg["live"]["enabled"]:
        raise TradeError("live trading is off: set [live] enabled = true in config.toml")
    return LiveExecutor(cfg)


class Engine:
    def __init__(self, cfg, live_executor=None, auto_entries=None, auto_exits=None):
        self.cfg = cfg
        self.live = live_executor is not None
        self.live_executor = live_executor
        lc = cfg["live"]
        # Paper defaults to fully automatic. Live entries need [live] auto_trade.
        self.auto_entries = (lc["auto_trade"] if self.live else True) if auto_entries is None else auto_entries
        self.auto_exits = (lc["auto_exits"] if self.live else True) if auto_exits is None else auto_exits
        self.candidates = {}        # token -> row shown in the terminal
        self.last_cycle = None
        self.stop = threading.Event()
        self._wake = threading.Event()
        self.pf = None
        self.rcon = None

    def _ensure_open(self):
        # Created lazily so they belong to the thread that runs the engine.
        if self.pf is None:
            self.pf = open_portfolio(self.cfg, self.live_executor)
            self.rcon = db.connect(self.cfg["general"]["db_path"])   # wallets, caches

    def wake(self):
        """Start the next cycle now instead of waiting."""
        self._wake.set()

    # --- positions -----------------------------------------------------
    def manage_positions(self):
        positions = self.pf.open_positions()
        if not positions:
            return
        pairs = attempt("position prices", dexscreener.pairs_for_tokens,
                        self.cfg["general"]["chain"], [p["token"] for p in positions])
        if pairs is None:
            return
        for pos in positions:
            pair = pairs.get(pos["token"])
            if not pair or not pair.get("priceUsd"):
                # No price means we cannot tell what the position is worth. Keep the
                # last known price and say so rather than inventing an exit.
                log.warning("no price for open position %s; leaving it unchanged", pos["symbol"])
                continue
            try:
                self.pf.manage(pos, float(pair["priceUsd"]), strategy._num(pair, "liquidity", "usd"),
                               apply_exits=self.auto_exits)
            except (TradeError, DryRun, *FETCH_ERRORS) as e:
                # The position stays open, so the exit is retried on the next check.
                log.error("exit for %s failed: %s", pos["symbol"], e)

    # --- scanning ------------------------------------------------------
    def scan(self):
        cfg, pf, con = self.cfg, self.pf, self.rcon
        g, f, s, w = cfg["general"], cfg["filters"], cfg["strategy"], cfg["wallets"]
        chain = g["chain"]

        found = attempt("dexscreener discovery", dexscreener.discover, chain) or {}
        for addr in attempt("geckoterminal trending", geckoterminal.trending_tokens, chain) or []:
            found.setdefault(addr, 0)
        pairs = attempt("pair data", dexscreener.pairs_for_tokens, chain, found) or {}

        held = {p["token"] for p in pf.open_positions()}
        shortlist = []
        for addr, pair in pairs.items():
            # Tokens already held are managed by the exit rules, not re-scored.
            if addr not in held and strategy.basic_reject(pair, f) is None:
                quick = strategy.momentum(pair) + strategy.flow(pair, None)
                shortlist.append((quick, addr, pair))
        shortlist.sort(key=lambda c: c[0], reverse=True)
        log.info("discovered %d tokens, %d with pair data, %d passed basic filters",
                 len(found), len(pairs), len(shortlist))

        self.candidates = {addr: self._row(pair, None, "", "queued") for _, addr, pair in shortlist}

        followed = wallets.smart_wallets(con, w["smart_min_realized_pnl_usd"],
                                         w["smart_min_winning_tokens"]) | set(w["watchlist"])
        x_on = cfg["x"]["enabled"] and bool(x.token())
        x_left = cfg["x"]["max_lookups_per_cycle"]

        for _, addr, pair in shortlist[:g["max_deep_candidates"]]:
            if self.stop.is_set():
                return
            # Deep analysis is slow (GeckoTerminal rate limits), so re-check exits
            # before every candidate instead of once per cycle.
            self.manage_positions()
            symbol = pair["baseToken"]["symbol"]
            pool = pair["pairAddress"]
            trades = attempt(f"{symbol} trades", geckoterminal.trades, chain, pool)
            stats = None
            if trades:
                wallets.record(con, addr, trades, w["bot_max_trades_per_window"])
                stats = wallets.trade_stats(trades, followed)
            rug = attempt(f"{symbol} rugcheck", db.cached, con, f"rug:{addr}", 3600,
                          lambda: rugcheck.summary(addr))
            reason = strategy.deep_reject(rug, stats, f)
            if reason:
                log.info("skip %-10s %s", symbol, reason)
                self.candidates[addr] = self._row(pair, None, "", "skip: " + reason)
                continue

            candles = attempt(f"{symbol} candles", geckoterminal.candles, chain, pool)
            components = {
                "momentum": strategy.momentum(pair),
                "flow": strategy.flow(pair, stats),
                "ta": strategy.technicals(ta.analyze(candles) if candles else None),
                "wallets": strategy.wallet_signal(stats),
                "social": None,
            }
            total = strategy.score(components, s)
            # X quota is scarce: only look up tokens that are already close to an entry.
            if x_on and x_left > 0 and total >= s["entry_score"] - 15:
                x_left -= 1
                xr = attempt(f"{symbol} X research", db.cached, con, f"x:{addr}",
                             cfg["x"]["cache_minutes"] * 60, lambda: x.research(addr, symbol))
                components["social"] = strategy.social(xr)
                total = strategy.score(components, s)

            parts = " ".join(f"{k[:3]}={v:.2f}" for k, v in components.items() if v is not None)
            log.info("score %-10s %5.1f  %s", symbol, total, parts)
            status = "below entry score"
            if total >= s["entry_score"]:
                blocked = pf.can_open(addr)
                if blocked:
                    status = "signal; " + blocked
                elif not self.auto_entries:
                    status = "SIGNAL (auto-buy off)"
                    log.info("signal %s %.0f: auto-buy is off, not buying", symbol, total)
                else:
                    status = self._enter(addr, symbol, pool, pair, total)
            self.candidates[addr] = self._row(pair, total, parts, status)

    def _enter(self, addr, symbol, pool, pair, total):
        try:
            self.pf.buy(addr, symbol, pool, float(pair["priceUsd"]),
                        strategy._num(pair, "liquidity", "usd"), total)
            return "BOUGHT"
        except DryRun as e:
            log.info("%s", e)
            return "dry run OK"
        except (TradeError, *FETCH_ERRORS) as e:
            log.error("buy %s refused/failed: %s", symbol, e)
            return f"buy failed: {e}"

    @staticmethod
    def _row(pair, score, parts, status):
        return {
            "symbol": pair["baseToken"]["symbol"],
            "address": pair["baseToken"]["address"],
            "pair": pair["pairAddress"],
            "price": float(pair.get("priceUsd") or 0),
            "liquidity": strategy._num(pair, "liquidity", "usd"),
            "mcap": pair.get("marketCap") or pair.get("fdv") or 0,
            "h1": strategy._num(pair, "priceChange", "h1"),
            "score": score,
            "parts": parts,
            "status": status,
        }

    # --- loop ----------------------------------------------------------
    def cycle(self):
        self._ensure_open()
        self.manage_positions()
        self.scan()
        self.last_cycle = time.time()
        log.info("equity $%.2f | cash $%.2f | open positions %d",
                 self.pf.equity(), self.pf.cash, len(self.pf.open_positions()))

    def run_forever(self):
        while not self.stop.is_set():
            started = time.time()
            try:
                self.cycle()
            except Exception:
                log.exception("cycle failed")
            pause = max(5, self.cfg["general"]["cycle_seconds"] - (time.time() - started))
            self._wake.wait(pause)
            self._wake.clear()
