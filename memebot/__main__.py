"""Entry point.

    python -m memebot terminal [--live]   interactive trading terminal
    python -m memebot run [--live]        headless bot loop
    python -m memebot status [--live]     print portfolio summary
"""
import argparse
import logging
import os
import tomllib

from . import wallets
from .engine import Engine, make_live_executor, open_portfolio
from .executor import TradeError
from .sources import x

log = logging.getLogger("memebot")


def load_config(path):
    with open(path, "rb") as f:
        return tomllib.load(f)


def live_executor_or_exit(cfg):
    try:
        return make_live_executor(cfg)
    except TradeError as e:
        raise SystemExit(f"Cannot start live mode: {e}")


def setup_logging(cfg, console=True):
    os.makedirs(os.path.dirname(cfg["general"]["log_path"]) or ".", exist_ok=True)
    handlers = [logging.FileHandler(cfg["general"]["log_path"])]
    if console:
        handlers.append(logging.StreamHandler())
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        handlers=handlers)


def run(cfg, live, once):
    ex = live_executor_or_exit(cfg) if live else None
    engine = Engine(cfg, ex)
    if ex:
        log.warning("%s mode, wallet %s | auto-buy %s | auto-exits %s", ex.name, ex.pubkey,
                    "on" if engine.auto_entries else "off", "on" if engine.auto_exits else "off")
    if cfg["x"]["enabled"] and not x.token():
        log.info("X research disabled: X_BEARER_TOKEN is not set")
    if once:
        engine.cycle()
    else:
        engine.run_forever()


def realized_pnl(pf):
    rows = pf.con.execute("SELECT cost_usd, proceeds_usd, status FROM positions").fetchall()
    return sum(r["proceeds_usd"] - r["cost_usd"] for r in rows if r["status"] == "closed")


def status(cfg, live):
    ex = live_executor_or_exit(cfg) if live else None
    pf = open_portfolio(cfg, ex)
    con = pf.con
    equity = pf.equity()
    if ex:
        print(f"{ex.name} wallet {ex.pubkey}  SOL value ${pf.cash:,.2f}  "
              f"positions ${pf.exposure():,.2f}  realized P&L {realized_pnl(pf):+,.2f}")
    else:
        start = cfg["risk"]["starting_cash_usd"]
        print(f"PAPER TRADING (simulated)  equity ${equity:,.2f}  cash ${pf.cash:,.2f}  "
              f"P&L {equity - start:+,.2f} ({equity / start - 1:+.1%})")
    print("\nOpen positions:")
    for p in pf.open_positions():
        value = p["tokens"] * p["last_price"]
        print(f"  {p['symbol']:<10} value ${value:8.2f}  entry {p['entry_price']:.8g}  "
              f"last {p['last_price']:.8g}  {p['last_price'] / p['entry_price'] - 1:+.1%}")
    closed = con.execute("SELECT * FROM positions WHERE status='closed' ORDER BY exit_ts").fetchall()
    wins = sum(p["proceeds_usd"] > p["cost_usd"] for p in closed)
    print(f"\nClosed positions: {len(closed)} ({wins} profitable)")
    for p in closed[-15:]:
        print(f"  {p['symbol']:<10} {p['proceeds_usd'] - p['cost_usd']:+8.2f} USD  {p['exit_reason']}")
    rcon = open_portfolio(cfg).con
    n = rcon.execute("SELECT COUNT(DISTINCT wallet) AS n FROM wallet_trades").fetchone()["n"]
    smart = wallets.smart_wallets(rcon, cfg["wallets"]["smart_min_realized_pnl_usd"],
                                  cfg["wallets"]["smart_min_winning_tokens"])
    print(f"\nWallets observed: {n}  |  currently rated smart: {len(smart)}")


def main():
    ap = argparse.ArgumentParser(prog="memebot")
    ap.add_argument("command", choices=["terminal", "run", "status"])
    ap.add_argument("--config", default="config.toml")
    ap.add_argument("--live", action="store_true",
                    help="trade the real wallet (needs [live] enabled = true and a key)")
    ap.add_argument("--once", action="store_true", help="run: a single cycle, then exit")
    args = ap.parse_args()
    cfg = load_config(args.config)
    if args.command == "status":
        return status(cfg, args.live)
    if args.command == "terminal":
        setup_logging(cfg, console=False)
        from .terminal import run_terminal   # textual is only needed for the terminal
        ex = live_executor_or_exit(cfg) if args.live else None
        return run_terminal(cfg, ex)
    setup_logging(cfg)
    run(cfg, args.live, args.once)


if __name__ == "__main__":
    main()
