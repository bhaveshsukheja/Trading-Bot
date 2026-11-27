# Trading-Bot

A Solana memecoin bot with an interactive trading terminal. It scans the market
in a loop, scores tokens, and manages positions with strict risk limits.

It runs in **paper mode** (simulated money) unless you deliberately switch on
live trading, which swaps real SOL through the Jupiter aggregator from a wallet
whose key you provide. Read "Live trading" below before doing that.

## Read this first

- **No bot can always make a profit.** Most memecoins go to zero, and most
  memecoin traders lose money. This bot is a disciplined way to test a strategy,
  not a money machine.
- The scoring weights and thresholds in `config.toml` are **untested heuristics**.
  They have not been backtested. Expect to tune or discard them.
- Paper results are optimistic. Real trading adds failed transactions, MEV
  sandwiching, and tokens whose liquidity is pulled before you can sell (in a
  real rug you get nothing, while the simulation still books a sale).
- Open positions are re-checked roughly every 10–60 seconds, depending on API
  rate limits. A memecoin can fall much further than the stop-loss level between
  checks.

## What it does each cycle

1. **Manages open positions** – fresh price from DexScreener, then stop loss,
   partial take profit, trailing stop, max hold time, liquidity-collapse exit.
2. **Discovers tokens** – DexScreener boosted / newly profiled tokens plus
   GeckoTerminal trending pools.
3. **Hard filters** – liquidity, 24h volume, market cap, pool age.
4. **Deep analysis** of the best few candidates:
   - **Safety** – RugCheck risk report; any "danger" risk is an automatic skip.
   - **Order flow** – last 300 trades: buy/sell pressure, unique buyers vs
     sellers, and a wash-trading check (one wallet dominating volume).
   - **Technical analysis** – EMA 9/21, RSI 14, VWAP and volume spike on
     5-minute candles.
   - **Wallet tracking** – see below.
   - **X research** – recent posts, unique authors and keyword sentiment
     (optional, needs an API token).
5. **Scores 0–100** and paper-buys anything at or above `entry_score`, subject to
   position size, max positions, daily loss limit and re-entry cooldown.

## Data sources and their limits

| Source | Used for | Notes |
| --- | --- | --- |
| DexScreener API | discovery, prices, liquidity, volume | free, no key |
| GeckoTerminal API | candles, trades, trending | free, no key; rate-limits hard (HTTP 429), which is why only 5 tokens get deep analysis per cycle |
| RugCheck API | token safety | free, no key; Solana only |
| X API v2 | social research | needs `X_BEARER_TOKEN`. **This code path has never been run against the live API** – verify it against the current X API docs and your access tier |
| TradingView | – | **Not used.** As far as we know TradingView offers no official public API for reading chart data (verify on their site; scraping it may breach their terms). The bot computes the same indicators itself from candles |

**Wallet tracking:** the bot records every trade it sees in pools it analyses and
rates a wallet "smart" once it has realised at least `smart_min_realized_pnl_usd`
profit across `smart_min_winning_tokens` tokens. This list starts empty and only
knows trades the bot has observed, so it takes time to become useful. You can add
wallets you already trust to `[wallets] watchlist` in `config.toml`. High-frequency
wallets are treated as bots and ignored.

## Running it

Requires Python 3.11+.

```bash
pip install -r requirements.txt
```

The trading terminal (bot runs in the background while you watch and trade):

```bash
python -m memebot terminal
```

Headless bot loop, and a printed summary:

```bash
python -m memebot run
```

```bash
python -m memebot status
```

Add `--live` to any of them to use the real wallet (see below).
`python -m memebot run --once` runs a single cycle. Paper state lives in
`data/bot.sqlite`, live state in `data/live.sqlite`, the log in `data/bot.log`
(all git-ignored).

### Terminal commands

| Command | What it does |
| --- | --- |
| `buy <symbol\|address> [usd]` | shows a quote, price impact and RugCheck result, then waits for `yes` |
| `sell <symbol\|#id> [percent]` | sells part or all of a position, after `yes` |
| `panic` | sells every open position, after `yes` |
| `info <symbol\|address>` | price, liquidity, price changes, RugCheck, filter result |
| `auto on\|off` | let the bot buy its own signals |
| `exits on\|off` | automatic stop loss / take profit / trailing stop |
| `scan` (or F5) | start a scan cycle now |
| `wallet`, `history`, `help`, `quit` (or Ctrl+Q) | |

A confirmation expires after 60 seconds; anything other than `yes` cancels it.

## Live trading

**This spends real money. Memecoins can go to zero within minutes, and you can
lose everything you put in the wallet.** In paper testing so far the strategy
has lost money: its first five closed trades were all losses, and the
positions it was still holding had lost roughly 90–98% two weeks later.

How it works: buys swap SOL into the token, sells swap back to SOL, using
Jupiter's free `lite-api.jup.ag` endpoints. Transactions are built by Jupiter,
**signed locally** (the key never leaves your machine and is never logged or
saved), and sent through a Solana RPC node.

Setup, in this order:

1. Create a **brand-new wallet** used only for this bot, and fund it with an
   amount you are prepared to lose entirely. Never use your main wallet.
2. Export its private key and put it in the environment (not in any file in
   this repo):

   ```bash
   export SOLANA_PRIVATE_KEY=<base58 private key>
   ```

   or point `SOLANA_KEYPAIR_PATH` at a `solana-keygen` JSON file.
3. Recommended: use your own RPC endpoint. The public one rate-limits and is
   unreliable for sending transactions.

   ```bash
   export SOLANA_RPC_URL=<your RPC URL>
   ```

4. In `config.toml` set `[live] enabled = true`. Leave `dry_run = true` and
   start the terminal with `--live`: every trade is built, signed and
   **simulated** on-chain, but nothing is sent. Check the log says
   "simulation OK".
5. Only then set `dry_run = false`. Start with manual trades. Automatic live
   buying additionally needs `auto_trade = true` and `auto on` in the terminal.

Hard limits (in `[live]`, enforced on every manual and automatic buy):
`max_position_usd` per trade, `max_total_exposure_usd` across open
positions, `max_daily_loss_usd` per UTC day, `max_price_impact_pct`, slippage
caps, and a `min_sol_reserve` left for fees. Sells are never blocked by price
impact, because getting out matters more than the price.

What has and has not been tested:

- Tested against the real APIs with a throwaway, **unfunded** wallet: Jupiter
  quotes, swap-transaction building, local signing, on-chain simulation, wallet
  balance reads, and every refusal path.
- **Not tested: a real, funded swap being sent and confirmed.** I had no
  funded wallet to test with. Your first live trades (small ones) are that test.
  If a transaction is not confirmed in time, the bot re-checks the wallet's
  balance to decide whether it landed; check the signature on a Solana explorer
  if anything looks wrong.
- Known risks it does not protect against: MEV/sandwich attacks, tokens that
  block selling (honeypots; RugCheck catches some), transfer-fee tokens, and the
  price moving between the 2–60 second checks.

To enable X research, set the token before starting:

```bash
export X_BEARER_TOKEN=...
```

To keep it running unattended, run it on an always-on machine (a small VPS is
enough) under a process supervisor such as systemd, Docker with a restart
policy, or `tmux`. The bot survives restarts because all state is in SQLite.

## Tests

```bash
python -m unittest discover -s tests
```

Nothing here is financial advice.
