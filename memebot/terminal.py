"""Interactive trading terminal (Textual).

The bot keeps running in a background thread while you watch positions and
signals and trade by hand. Every manual trade shows a preview and only runs
after you type `yes`.
"""
import logging
import re
import threading
import time

from rich.text import Text
from textual.app import App, ComposeResult
from textual.containers import Horizontal, Vertical
from textual.widgets import DataTable, Footer, Input, RichLog, Static

from . import strategy
from .engine import FETCH_ERRORS, Engine, open_portfolio
from .executor import DryRun, TradeError
from .sources import dexscreener, rugcheck

log = logging.getLogger("memebot")

ADDRESS = re.compile(r"^[1-9A-HJ-NP-Za-km-z]{32,44}$")   # base58 Solana address
CONFIRM_SECONDS = 60

HELP = """[b]Commands[/b]
  buy <symbol|address> [usd]   buy (default size from config); shows a preview first
  sell <symbol|#id> [percent]  sell part or all of a position (default 100)
  panic                        sell every open position
  info <symbol|address>        price, liquidity and RugCheck safety report
  auto on|off                  let the bot buy signals by itself
  exits on|off                 automatic stop loss / take profit / trailing stop
  scan                         start a scan cycle now
  wallet                       wallet address and balances
  history                      last 15 fills
  yes / no                     confirm or cancel the pending trade
  help, quit"""


class UiLogHandler(logging.Handler):
    """Forwards log records to the terminal's log pane from any thread."""

    def __init__(self, app):
        super().__init__(logging.INFO)
        self.app = app

    def emit(self, record):
        level = {"WARNING": "yellow", "ERROR": "red"}.get(record.levelname, "")
        msg = record.getMessage()
        if msg.startswith(("BUY", "SELL", "sent ")):
            level = "bold green" if msg.startswith("BUY") else "bold magenta"
        line = Text(time.strftime("%H:%M:%S ") + msg, style=level)
        if threading.current_thread() is threading.main_thread():
            self.app.write(line)
        else:
            try:
                self.app.call_from_thread(self.app.write, line)
            except RuntimeError:
                pass   # app is shutting down


class TradingTerminal(App):
    TITLE = "memebot"
    CSS = """
    #banner { height: 3; padding: 0 1; content-align: left middle; }
    #banner.paper { background: $primary-darken-2; }
    #banner.dry { background: $warning-darken-2; }
    #banner.live { background: $error; color: white; text-style: bold; }
    #tables { height: 1fr; }
    #positions-box { width: 45%; }
    .title { height: 1; padding: 0 1; background: $panel; text-style: bold; }
    DataTable { height: 1fr; }
    #log { height: 12; border-top: solid $panel; }
    #cmd { dock: bottom; }
    """
    BINDINGS = [("ctrl+q", "quit_app", "Quit"), ("f5", "scan", "Scan now")]

    def __init__(self, cfg, live_executor=None):
        super().__init__()
        self.cfg = cfg
        self.ex = live_executor
        self.engine = Engine(cfg, live_executor)
        self.pending = None   # (description, function, expires_at)

    # --- layout --------------------------------------------------------
    def compose(self) -> ComposeResult:
        yield Static("", id="banner")
        with Horizontal(id="tables"):
            with Vertical(id="positions-box"):
                yield Static("Open positions", classes="title")
                yield DataTable(id="positions", zebra_stripes=True, cursor_type="row")
            with Vertical():
                yield Static("Scanner (latest cycle)", classes="title")
                yield DataTable(id="candidates", zebra_stripes=True, cursor_type="row")
        yield RichLog(id="log", markup=True, wrap=True, max_lines=2000)
        yield Input(placeholder="type a command (help) and press Enter", id="cmd")
        yield Footer()

    def on_mount(self):
        self.query_one("#positions", DataTable).add_columns(
            "#", "Token", "Value $", "Cost $", "P&L", "Entry", "Last", "Held")
        self.query_one("#candidates", DataTable).add_columns(
            "Token", "Score", "Status", "Liq $", "MCap $", "1h", "Components")
        banner = self.query_one("#banner", Static)
        banner.add_class("paper" if not self.ex else "dry" if self.ex.dry_run else "live")
        logging.getLogger("memebot").addHandler(UiLogHandler(self))
        self.write(HELP)
        if self.ex and not self.ex.dry_run:
            self.write("[b red]LIVE MODE: trades here spend real SOL from wallet "
                       f"{self.ex.pubkey}.[/b red]")
        threading.Thread(target=self.engine.run_forever, daemon=True, name="engine").start()
        self.set_interval(5, self.refresh_snapshot)
        self.refresh_snapshot()
        self.query_one("#cmd", Input).focus()

    def write(self, msg):
        self.query_one("#log", RichLog).write(msg)

    def background(self, fn, *args):
        """Run blocking work (network, trades) off the UI thread."""
        def wrapper():
            try:
                fn(*args)
            except (TradeError, *FETCH_ERRORS) as e:
                log.error("%s", e)
            except DryRun as e:
                log.info("%s", e)
            except Exception as e:   # keep the terminal alive, but show the error
                log.exception("command failed: %s", e)
        threading.Thread(target=wrapper, daemon=True).start()

    # --- periodic refresh ---------------------------------------------
    def refresh_snapshot(self):
        self.background(self._snapshot)

    def _snapshot(self):
        pf = open_portfolio(self.cfg, self.ex)
        try:
            positions = [dict(p) for p in pf.open_positions()]
            cash = pf.cash
            exposure = pf.exposure()
            closed = pf.con.execute(
                "SELECT cost_usd, proceeds_usd FROM positions WHERE status='closed'").fetchall()
        finally:
            pf.con.close()
        realized = sum(r["proceeds_usd"] - r["cost_usd"] for r in closed)
        self.call_from_thread(self._render, positions, cash, exposure, realized)

    def _render(self, positions, cash, exposure, realized):
        e = self.engine
        if not self.ex:
            mode = "PAPER (simulated money)"
        elif self.ex.dry_run:
            mode = "LIVE DRY RUN (simulates, sends nothing)"
        else:
            mode = "LIVE: REAL MONEY"
        wallet = f"  wallet {self.ex.pubkey[:4]}…{self.ex.pubkey[-4:]}" if self.ex else ""
        last = time.strftime("%H:%M:%S", time.localtime(e.last_cycle)) if e.last_cycle else "running"
        self.query_one("#banner", Static).update(
            f"{mode}{wallet}\n"
            f"equity ${cash + exposure:,.2f}   cash ${cash:,.2f}   in positions ${exposure:,.2f}   "
            f"realized P&L {realized:+,.2f}   auto-buy {'ON' if e.auto_entries else 'off'}   "
            f"auto-exits {'ON' if e.auto_exits else 'off'}   last cycle {last}")

        table = self.query_one("#positions", DataTable)
        table.clear()
        for p in positions:
            value = p["tokens"] * p["last_price"]
            pnl = p["last_price"] / p["entry_price"] - 1
            held = (time.time() - p["entry_ts"]) / 3600
            table.add_row(f"#{p['id']}", p["symbol"], f"{value:,.2f}", f"{p['cost_usd']:,.2f}",
                          Text(f"{pnl:+.1%}", style="green" if pnl >= 0 else "red"),
                          f"{p['entry_price']:.6g}", f"{p['last_price']:.6g}", f"{held:.1f}h")

        table = self.query_one("#candidates", DataTable)
        table.clear()
        rows = sorted(e.candidates.values(), key=lambda r: -(r["score"] or -1))
        for r in rows[:40]:
            score = "" if r["score"] is None else f"{r['score']:.0f}"
            style = ("bold green" if "SIGNAL" in r["status"] or r["status"] == "BOUGHT"
                     else "dim" if r["status"].startswith(("skip", "queued")) else "")
            table.add_row(r["symbol"], score, Text(r["status"][:34], style=style),
                          f"{r['liquidity']:,.0f}", f"{r['mcap']:,.0f}", f"{r['h1']:+.0f}%", r["parts"])

    # --- commands ------------------------------------------------------
    def on_input_submitted(self, event: Input.Submitted):
        text = event.value.strip()
        event.input.value = ""
        if not text:
            return
        self.write(f"[b]> {text}[/b]")
        cmd, *args = text.split()
        cmd = cmd.lower()

        if self.pending and cmd not in ("yes", "y"):
            self.pending = None
            self.write("pending trade cancelled")
            if cmd in ("no", "n", "cancel"):
                return
        handler = getattr(self, f"cmd_{cmd}", None)
        if handler is None:
            self.write(f"unknown command '{cmd}'; type help")
            return
        try:
            handler(*args)
        except TypeError:
            self.write(f"wrong arguments for {cmd}; type help")

    def cmd_help(self):
        self.write(HELP)

    def cmd_quit(self):
        self.action_quit_app()

    def action_quit_app(self):
        self.engine.stop.set()
        self.engine.wake()
        self.exit()

    def action_scan(self):
        self.cmd_scan()

    def cmd_scan(self):
        self.engine.wake()
        self.write("scan cycle requested (starts as soon as the current step finishes)")

    def cmd_auto(self, state):
        if state not in ("on", "off"):
            return self.write("usage: auto on|off")
        if state == "on" and self.ex and not self.ex.dry_run and not self.cfg["live"]["auto_trade"]:
            return self.write("[red]refused: automatic LIVE buying also needs [live] auto_trade = true "
                              "in config.toml[/red]")
        self.engine.auto_entries = state == "on"
        self.write(f"auto-buy {state}")

    def cmd_exits(self, state):
        if state not in ("on", "off"):
            return self.write("usage: exits on|off")
        self.engine.auto_exits = state == "on"
        self.write(f"automatic exits {state}"
                   + ("" if state == "on" else " [yellow](positions will NOT be stopped out)[/yellow]"))

    def cmd_yes(self):
        if not self.pending:
            return self.write("nothing to confirm")
        desc, fn, expires = self.pending
        self.pending = None
        if time.time() > expires:
            return self.write("confirmation expired; run the command again for a fresh quote")
        self.write(f"executing: {desc}")
        self.background(fn)

    cmd_y = cmd_yes

    def cmd_no(self):
        self.write("nothing pending")

    def _resolve_token(self, arg):
        if ADDRESS.match(arg):
            return arg
        for addr, row in self.engine.candidates.items():
            if row["symbol"].lower() == arg.lower():
                return addr
        raise TradeError(f"'{arg}' is not in the scanner list; use the token's mint address")

    def _pair(self, token):
        pair = dexscreener.pairs_for_tokens(self.cfg["general"]["chain"], [token]).get(token)
        if not pair or not pair.get("priceUsd"):
            raise TradeError("no DexScreener pair with a price for this token")
        return pair

    # buy ---------------------------------------------------------------
    def cmd_buy(self, target, usd=None):
        try:
            usd = None if usd is None else float(usd.lstrip("$"))
        except ValueError:
            return self.write("usage: buy <symbol|address> [usd]")
        self.background(self._prepare_buy, target, usd)

    def _prepare_buy(self, target, usd):
        token = self._resolve_token(target)
        pair = self._pair(token)
        pf = open_portfolio(self.cfg, self.ex)
        try:
            blocked = pf.can_open(token, manual=True)
            if blocked:
                raise TradeError(f"not allowed: {blocked}")
            usd = pf.default_size() if usd is None else usd
            pf.ex.guard_buy(usd, pf.exposure(), pf.day_loss())   # fail before asking, not after
            price = float(pair["priceUsd"])
            liq = strategy._num(pair, "liquidity", "usd")
            preview = pf.ex.preview_buy(token, usd, price, liq)
        finally:
            pf.con.close()
        rug = None
        try:
            rug = rugcheck.summary(token)
        except FETCH_ERRORS:
            pass
        symbol = pair["baseToken"]["symbol"]
        safety = ("RugCheck: unavailable" if rug is None else
                  f"RugCheck score {rug['score']}" + (f"  DANGER: {', '.join(rug['danger'])}"
                                                       if rug["danger"] else ""))
        where = "REAL SOL" if self.ex and not self.ex.dry_run else (
            "dry run, nothing sent" if self.ex else "paper money")
        desc = (f"BUY {symbol} for ${usd:,.2f} ({where})\n"
                f"  price ${price:.8g}  liquidity ${liq:,.0f}  est. {preview['tokens']:,.2f} tokens  "
                f"price impact {preview['impact']:.2%}"
                + (f"  route {preview['route']}" if preview.get("route") else "") + f"\n  {safety}")

        def execute():
            p = open_portfolio(self.cfg, self.ex)
            try:
                p.buy(token, symbol, pair["pairAddress"], price, liq, 0, usd=usd, reason="manual")
            finally:
                p.con.close()
            self.call_from_thread(self.refresh_snapshot)
        self.call_from_thread(self._set_pending, desc, execute)

    def _set_pending(self, desc, fn):
        self.pending = (desc, fn, time.time() + CONFIRM_SECONDS)
        self.write(f"[b yellow]{desc}\nType yes within {CONFIRM_SECONDS}s to confirm, "
                   f"anything else cancels.[/b yellow]")

    # sell --------------------------------------------------------------
    def _find_positions(self, pf, target):
        positions = pf.open_positions()
        if target.startswith("#"):
            found = [p for p in positions if str(p["id"]) == target[1:]]
        else:
            found = [p for p in positions if p["symbol"].lower() == target.lower() or p["token"] == target]
        if not found:
            raise TradeError(f"no open position matches '{target}'")
        return found[0]

    def cmd_sell(self, target, pct="100"):
        try:
            fraction = float(pct.rstrip("%")) / 100
        except ValueError:
            return self.write("usage: sell <symbol|#id> [percent]")
        if not 0 < fraction <= 1:
            return self.write("percent must be between 0 and 100")
        self.background(self._prepare_sell, target, fraction)

    def _prepare_sell(self, target, fraction):
        pf = open_portfolio(self.cfg, self.ex)
        try:
            pos = dict(self._find_positions(pf, target))
        finally:
            pf.con.close()
        pair = self._pair(pos["token"])
        price, liq = float(pair["priceUsd"]), strategy._num(pair, "liquidity", "usd")
        value = pos["tokens"] * fraction * price
        desc = (f"SELL {fraction:.0%} of {pos['symbol']} (#{pos['id']}), about ${value:,.2f} at "
                f"${price:.8g}" + ("  [REAL]" if self.ex and not self.ex.dry_run else ""))

        def execute():
            p = open_portfolio(self.cfg, self.ex)
            try:
                p.sell(pos, fraction, price, liq, "manual")
            finally:
                p.con.close()
            self.call_from_thread(self.refresh_snapshot)
        self.call_from_thread(self._set_pending, desc, execute)

    def cmd_panic(self):
        pf = open_portfolio(self.cfg, self.ex)
        try:
            positions = [dict(p) for p in pf.open_positions()]
        finally:
            pf.con.close()
        if not positions:
            return self.write("no open positions")

        def execute():
            pairs = dexscreener.pairs_for_tokens(self.cfg["general"]["chain"],
                                                 [p["token"] for p in positions])
            p = open_portfolio(self.cfg, self.ex)
            try:
                for pos in positions:
                    pair = pairs.get(pos["token"]) or {}
                    price = float(pair.get("priceUsd") or pos["last_price"])
                    try:
                        p.sell(pos, 1.0, price, strategy._num(pair, "liquidity", "usd"), "panic")
                    except (TradeError, DryRun, *FETCH_ERRORS) as e:
                        log.error("panic sell %s failed: %s", pos["symbol"], e)
            finally:
                p.con.close()
            self.call_from_thread(self.refresh_snapshot)
        self._set_pending(f"SELL ALL {len(positions)} open positions: "
                          + ", ".join(p["symbol"] for p in positions), execute)

    # info --------------------------------------------------------------
    def cmd_info(self, target):
        self.background(self._info, target)

    def _info(self, target):
        token = self._resolve_token(target)
        pair = self._pair(token)
        rug = rugcheck.summary(token)
        n = strategy._num
        lines = [
            f"[b]{pair['baseToken']['symbol']}[/b] {pair['baseToken'].get('name', '')}  {token}",
            f"  price ${float(pair['priceUsd']):.8g}  liquidity ${n(pair, 'liquidity', 'usd'):,.0f}  "
            f"mcap ${(pair.get('marketCap') or 0):,.0f}  24h vol ${n(pair, 'volume', 'h24'):,.0f}",
            f"  change 5m {n(pair, 'priceChange', 'm5'):+.1f}%  1h {n(pair, 'priceChange', 'h1'):+.1f}%  "
            f"6h {n(pair, 'priceChange', 'h6'):+.1f}%  24h {n(pair, 'priceChange', 'h24'):+.1f}%",
            f"  RugCheck score {rug['score']}" + (f"  DANGER: {', '.join(rug['danger'])}" if rug["danger"] else ""),
            f"  {pair.get('url', '')}",
        ]
        reject = strategy.basic_reject(pair, self.cfg["filters"])
        if reject:
            lines.append(f"  [yellow]fails the bot's filters: {reject}[/yellow]")
        self.call_from_thread(self.write, "\n".join(lines))

    # wallet / history --------------------------------------------------
    def cmd_wallet(self):
        if not self.ex:
            return self.write("paper mode: no wallet. Start with --live to use a real wallet.")
        self.background(self._wallet)

    def _wallet(self):
        lamports = self.ex.rpc.sol_balance(self.ex.pubkey)
        usd = lamports / 1e9 * self.ex.sol_price()
        self.call_from_thread(self.write, f"wallet {self.ex.pubkey}\n  {lamports / 1e9:.4f} SOL "
                                          f"(${usd:,.2f}), SOL price ${self.ex.sol_price():,.2f}")

    def cmd_history(self):
        pf = open_portfolio(self.cfg, self.ex)
        try:
            rows = pf.con.execute("SELECT * FROM fills ORDER BY id DESC LIMIT 15").fetchall()
        finally:
            pf.con.close()
        if not rows:
            return self.write("no fills yet")
        for r in reversed(rows):
            when = time.strftime("%m-%d %H:%M", time.localtime(r["ts"]))
            self.write(f"{when} {r['side'].upper():4} {r['symbol']:<10} ${r['usd']:8.2f} @ "
                       f"{r['price']:.6g}  {r['reason']}" + (f"  tx {r['tx']}" if r["tx"] else ""))


def run_terminal(cfg, live_executor=None):
    TradingTerminal(cfg, live_executor).run()
