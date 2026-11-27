"""Positions, risk limits and exit rules. Fills come from an executor:
simulated (PaperExecutor) or real Jupiter swaps (LiveExecutor)."""
import logging
import threading
import time

from . import db
from .executor import PaperExecutor

log = logging.getLogger("memebot.portfolio")

# The background bot and the terminal trade from different threads; one lock
# makes sure two of them never act on the same wallet/position at once.
TRADE_LOCK = threading.RLock()


class Portfolio:
    def __init__(self, con, cfg, executor=None):
        self.con = con
        self.cfg = cfg
        self.risk = cfg["risk"]
        self.exits = cfg["exits"]
        self.ex = executor or PaperExecutor(con, cfg)

    # --- state ---------------------------------------------------------
    @property
    def cash(self):
        return self.ex.cash_usd()

    def open_positions(self):
        return self.con.execute("SELECT * FROM positions WHERE status='open' ORDER BY id").fetchall()

    def exposure(self):
        return sum(p["tokens"] * p["last_price"] for p in self.open_positions())

    def equity(self):
        return self.cash + self.exposure()

    def _day_start_equity(self):
        today = time.strftime("%Y-%m-%d", time.gmtime())
        day = db.kv_get(self.con, "day")
        if not day or day["date"] != today:
            day = {"date": today, "equity": self.equity()}
            db.kv_set(self.con, "day", day)
        return day["equity"]

    def day_loss(self):
        return max(0.0, self._day_start_equity() - self.equity())

    def can_open(self, token, manual=False):
        """Returns None if a new position is allowed, else the reason it is not."""
        start = self._day_start_equity()
        if self.equity() <= start * (1 - self.risk["daily_loss_limit_pct"]):
            return "daily loss limit reached"
        positions = self.open_positions()
        if len(positions) >= self.risk["max_open_positions"]:
            return "max open positions"
        if any(p["token"] == token for p in positions):
            return "already held"
        if not manual:
            last = self.con.execute(
                "SELECT MAX(exit_ts) AS ts FROM positions WHERE token=?", (token,)).fetchone()["ts"]
            if last and time.time() - last < self.risk["reentry_cooldown_hours"] * 3600:
                return "re-entry cooldown"
        return None

    def default_size(self):
        usd = self.equity() * self.risk["position_pct"]
        if self.ex.live:
            usd = min(usd, self.cfg["live"]["max_position_usd"])
        return usd

    # --- execution -----------------------------------------------------
    def buy(self, token, symbol, pair, price, liquidity_usd, score, usd=None, reason=None):
        """Open a position. Raises TradeError / DryRun from the executor."""
        with TRADE_LOCK:
            usd = self.default_size() if usd is None else usd
            self.ex.guard_buy(usd, self.exposure(), self.day_loss())
            fill = self.ex.buy(token, usd, price, liquidity_usd)
            now = time.time()
            reason = reason or f"score {score:.0f}"
            self.con.execute(
                "INSERT INTO positions (token, symbol, pair, entry_ts, entry_price, tokens, cost_usd,"
                " last_price, peak_price, entry_liquidity, score) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (token, symbol, pair, now, fill.price, fill.tokens, fill.usd, price, price,
                 liquidity_usd, score))
            self._record_fill(now, token, symbol, "buy", fill, reason)
            log.info("BUY  %s $%.2f @ %.8g (%s)%s", symbol, fill.usd, fill.price, reason,
                     f" tx {fill.tx}" if fill.tx else "")
            return fill

    def sell(self, pos, fraction, price, liquidity_usd, reason):
        with TRADE_LOCK:
            # Re-read: another thread may have changed or closed it.
            pos = self.con.execute("SELECT * FROM positions WHERE id=?", (pos["id"],)).fetchone()
            if pos is None or pos["status"] != "open":
                return None
            closing = fraction >= 1
            fill = self.ex.sell(pos["token"], pos["tokens"] * fraction, price, liquidity_usd, closing)
            now = time.time()
            left = 0.0 if closing else max(0.0, pos["tokens"] - fill.tokens)
            self.con.execute(
                "UPDATE positions SET tokens=?, proceeds_usd=proceeds_usd+?, tp_done=?, status=?,"
                " exit_ts=?, exit_reason=? WHERE id=?",
                (left, fill.usd, pos["tp_done"] if closing else 1, "closed" if closing else "open",
                 now if closing else None, reason if closing else None, pos["id"]))
            self._record_fill(now, pos["token"], pos["symbol"], "sell", fill, reason)
            log.info("SELL %s %.0f%% $%.2f @ %.8g (%s)%s", pos["symbol"], fraction * 100, fill.usd,
                     fill.price, reason, f" tx {fill.tx}" if fill.tx else "")
            return fill

    def _record_fill(self, ts, token, symbol, side, fill, reason):
        self.con.execute(
            "INSERT INTO fills (ts, token, symbol, side, tokens, price, usd, reason, tx)"
            " VALUES (?,?,?,?,?,?,?,?,?)",
            (ts, token, symbol, side, fill.tokens, fill.price, fill.usd, reason, fill.tx))
        self.con.commit()

    # --- exits ---------------------------------------------------------
    def manage(self, pos, price, liquidity_usd, apply_exits=True):
        """Update a position with the latest price and, if enabled, apply the exit rules."""
        peak = max(pos["peak_price"], price)
        self.con.execute("UPDATE positions SET last_price=?, peak_price=? WHERE id=?",
                         (price, peak, pos["id"]))
        self.con.commit()
        if not apply_exits:
            return
        e = self.exits
        change = price / pos["entry_price"] - 1
        held_hours = (time.time() - pos["entry_ts"]) / 3600

        if liquidity_usd < pos["entry_liquidity"] * (1 - e["liquidity_drop_exit_pct"]):
            reason = "liquidity dropped"
        elif change <= -e["stop_loss_pct"]:
            reason = "stop loss"
        elif (peak / pos["entry_price"] - 1 >= e["trailing_activate_pct"]
              and price <= peak * (1 - e["trailing_stop_pct"])):
            reason = "trailing stop"
        elif held_hours >= e["max_hold_hours"]:
            reason = "max hold time"
        elif change >= e["take_profit_pct"] and not pos["tp_done"]:
            self.sell(pos, e["take_profit_fraction"], price, liquidity_usd, "take profit")
            return
        else:
            return
        self.sell(pos, 1.0, price, liquidity_usd, reason)
