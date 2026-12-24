# eToro Demo Auto Trader

A small Python agent that looks for trade ideas, checks them against hard risk limits, and asks for your approval before placing anything on your **eToro demo account**.

```
strategy -> risk checks -> your approval (y/N) -> demo order -> audit log
```

- Demo trading only. There is no real-account code path.
- Nothing is ever sent without you typing `y`.
- Not investment advice. No strategy here has a proven edge.

## Setup

```bash
uv add requests python-dotenv
uv add anthropic          # only if you want the LLM strategy
```

Create a `.env` file in the project root (and add it to `.gitignore`):

```
ETORO_API_KEY=...
ETORO_USER_KEY=...        # eToro web: Settings > Trading > API Key Management (Demo + Write)
ANTHROPIC_API_KEY=...     # LLM strategy only (needs API credits)
```

Pick the symbols to watch in `stocks_set.py`:

```python
stocks_set = {
    "AAPL", "MSFT", "NVDA",
    "VWRA.L",
}
```

Use eToro's exact tickers. Verify them with `--check` (below).

## Running it

The examples below are written as `python etoro_agent.py ...`. Run it however your project is set up, for example:

```bash
uv run python -m uv_py12_etoro_auto_trader.etoro_agent --strategy rules --dry-run
```

## Command reference

| Flag | Values | What it does |
|---|---|---|
| `--strategy` | `rules` (default), `file`, `llm`, `both` | Where trade ideas come from |
| `--signal` | `cross` (default), `trend` | Which rule the `rules` strategy uses |
| `--dry-run` | flag | Runs everything except sending orders |
| `--symbols` | one or more tickers | Overrides `stocks_set.py` for this run |
| `--check` | flag | Looks up symbols on eToro, prints IDs and recent prices, then exits |

### `--check`: verify your symbols

```bash
python etoro_agent.py --check
python etoro_agent.py --check --symbols GOOGL TSLA
```

**When to use:** after adding a new symbol, and any time something is skipped. It prints `NOT USABLE` for tickers eToro doesn't recognise. Compare the printed prices with the eToro app; some non-US instruments are quoted in pence or another currency.

### `--strategy rules`: moving-average signals (default)

```bash
python etoro_agent.py --strategy rules --dry-run
python etoro_agent.py --strategy rules --signal trend --dry-run
```

Compares the 20-day and 50-day average closing price for each symbol. On a signal it proposes a $100 long buy with a stop-loss 5% below and a take-profit 10% above the latest price.

| Signal | Fires when | Use it for |
|---|---|---|
| `cross` (default) | SMA20 has just moved above SMA50 | Day-to-day use. Selective, so most runs show "no signal" |
| `trend` | SMA20 is above SMA50 right now | Testing the approval flow, or seeing what's currently trending up |

It prints one line per symbol (price, both averages, signal or not), so a run with no suggestions always explains itself.

### `--strategy file`: your own ideas

```bash
python etoro_agent.py --strategy file --dry-run
```

Reads `suggestions.json` from the working directory:

```json
[
  {
    "symbol": "AAPL",
    "side": "buy",
    "amount_usd": 100,
    "stop_loss_rate": 313.5,
    "take_profit_rate": 363.0,
    "ref_price": 330.05,
    "rationale": "why I like it"
  }
]
```

**When to use:** to test the full flow without waiting for a signal, or to place a trade you decided on yourself. Stop-loss and take-profit are **absolute prices**, not percentages. Include `ref_price` to turn on the sanity checks (stop on the right side of the price, not more than 15% away).

### `--strategy llm`: ideas from Claude

```bash
python etoro_agent.py --strategy llm --dry-run
```

Sends price snapshots to Claude and asks for 0 to 3 long ideas. Position size is set by the code, not the model, and every idea goes through the same risk checks and approval.

**When to use:** as an idea generator once you have API credits. It can't see news or fundamentals. If the call fails (no credits, bad key), the run carries on without it.

### `--strategy both`: rules + LLM together

```bash
python etoro_agent.py --strategy both
```

Runs the rules and LLM strategies and keeps one suggestion per symbol. **When to use:** when you want both sources of ideas in a single review.

### `--dry-run`: see without sending

Shows each suggestion, applies the risk checks, and still asks `Execute? [y/N]`, but prints `[dry-run] would submit` instead of placing the order.

**When to use:** always, until you're happy with what the agent suggests. Drop it to place orders on the **demo** account.

### `--symbols`: one-off symbol list

```bash
python etoro_agent.py --strategy rules --symbols AAPL GOOGL --dry-run
```

Replaces `stocks_set.py` for that run only, and also sets the risk allowlist. **When to use:** trying a symbol without editing the file.

## Risk limits

Set in `Config` and enforced in code (the LLM can't override them):

| Limit | Default |
|---|---|
| Max per order | $500 |
| Max per day | $2,000 |
| Leverage | 1x only |
| Stop-loss | required |
| Stop distance | within 15% of price |
| Trades per symbol per day | 1 |
| Symbols | only those in `stocks_set.py` |

Blocked suggestions are printed with the reason and logged.

## Output

Every suggestion, block, approval, order and result is appended to `audit_log.jsonl`. The daily limits are calculated from this file, so keep it in the folder you run from.

## Known limitations

- Opens positions only; it can't close them. Close them in the eToro app.
- Doesn't know your open positions. The one-trade-per-symbol-per-day rule is the only guard against doubling up.
- Daily candles: running it more than once a day just repeats the same signals.
- Moving-average signals are basic and not predictive on their own. Run on demo for a good while before trusting any result.