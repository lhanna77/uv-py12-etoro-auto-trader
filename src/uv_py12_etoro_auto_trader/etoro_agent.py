"""
eToro DEMO trading agent: strategies -> risk checks -> human approval -> execution.

Setup:
    pip install requests anthropic          # anthropic only needed for the LLM strategy
    export ETORO_API_KEY=...                # eToro web: Settings > Trading > API Key Management
    export ETORO_USER_KEY=...               # key type: Demo + Write
    export ANTHROPIC_API_KEY=...            # LLM strategy only

Usage:
    python etoro_agent.py --check

    python etoro_agent.py --strategy rules --dry-run
    python etoro_agent.py --strategy rules --signal trend --dry-run
    python etoro_agent.py --strategy file                                               # suggestions.json (manual ideas)

    python etoro_agent.py --strategy llm --dry-run
    python etoro_agent.py --strategy both                                               # asks approval, executes on DEMO

Only demo trading endpoints are used. There is no real-account code path here.
Nothing in this file is investment advice, and no strategy here has a proven edge.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import time
import uuid
from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import dotenv
import requests

from uv_py12_etoro_auto_trader.stocks_set import stocks_set

dotenv.load_dotenv()

BASE_URL = "https://public-api.etoro.com"
DEMO_ORDERS_PATH = "/api/v2/trading/execution/demo/orders"
DEMO_LOOKUP_PATH = "/api/v2/trading/info/demo/orders:lookup"
SEARCH_PATH = "/api/v1/market-data/search"
CANDLES_PATH = "/api/v1/market-data/instruments/{iid}/history/candles/asc/{interval}/{count}"

# Order status ids, per eToro docs for the order lookup response.
FILLED = {3, 5}
REJECTED = {4, 10}
IN_FLIGHT = {1, 2, 11, 12}

# --------------------------------------------------------------------------- #
# Config and data
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class Config:
    api_key: str = field(default_factory=lambda: os.environ.get("ETORO_API_KEY", ""))
    user_key: str = field(default_factory=lambda: os.environ.get("ETORO_USER_KEY", ""))
    # Universe the strategies look at AND the only symbols the risk manager allows.
    # Must match eToro's internalSymbolFull tickers.
    allowed_symbols: frozenset[str] = frozenset(s.upper() for s in stocks_set)
    # Risk limits
    max_order_usd: float = 1276.0
    max_daily_usd: float = 2500.0
    max_leverage: int = 1
    max_orders_per_run: int = 5
    require_stop_loss: bool = True
    max_stop_distance_pct: float = 0.15      # reject stops further than 15% from ref price
    one_trade_per_symbol_per_day: bool = True
    # Sizing / strategy params
    order_usd: float = 638.0                 # size is set by code, never by the LLM
    interval: str = "OneDay"
    candles: int = 100
    sma_fast: int = 20
    sma_slow: int = 50
    stop_loss_pct: float = 0.50
    take_profit_pct: float = 0.25
    llm_model: str = "claude-sonnet-5-5"
    # Files
    audit_path: Path = Path("audit_log.jsonl")
    suggestions_path: Path = Path("suggestions.json")


@dataclass
class TradeSuggestion:
    symbol: str
    side: str                       # "buy" or "sellShort" (only ones the API supports)
    amount_usd: float
    stop_loss_rate: float | None    # absolute price, not a percentage
    take_profit_rate: float | None
    rationale: str = ""
    leverage: int = 1
    ref_price: float | None = None  # price the levels were derived from (enables sanity checks)
    source: str = ""                # "rules" / "llm" / "file"
    # Generated once per suggestion and reused on retries -> idempotent orders.
    request_id: str = field(default_factory=lambda: str(uuid.uuid4()))


# --------------------------------------------------------------------------- #
# Audit log (JSONL) - also the source of truth for daily limits
# --------------------------------------------------------------------------- #
class AuditLog:
    def __init__(self, path: Path):
        self.path = path

    def write(self, event: str, **data) -> None:
        row = {"ts": datetime.now(timezone.utc).isoformat(), "event": event, **data}
        with self.path.open("a") as f:
            f.write(json.dumps(row, default=str) + "\n")

    def _submitted_today(self) -> list[dict]:
        if not self.path.exists():
            return []
        today = datetime.now(timezone.utc).date().isoformat()
        rows = (json.loads(line) for line in self.path.read_text().splitlines() if line)
        return [r for r in rows if r["event"] == "submitted" and r["ts"].startswith(today)]

    def submitted_today_usd(self) -> float:
        return sum(r.get("amount_usd", 0.0) for r in self._submitted_today())

    def symbols_submitted_today(self) -> set[str]:
        return {r["symbol"] for r in self._submitted_today() if "symbol" in r}


# --------------------------------------------------------------------------- #
# eToro HTTP clients (demo trading + market data)
# --------------------------------------------------------------------------- #
class EtoroHttp:
    def __init__(self, cfg: Config, session: requests.Session | None = None):
        if not (cfg.api_key and cfg.user_key):
            raise RuntimeError("Set ETORO_API_KEY and ETORO_USER_KEY.")
        self.s = session or requests.Session()
        self.s.headers.update({"x-api-key": cfg.api_key, "x-user-key": cfg.user_key})

    def get(self, path: str, params: dict | None = None, attempts: int = 3) -> dict:
        for i in range(attempts):
            try:
                r = self.s.get(BASE_URL + path, params=params, timeout=15,
                               headers={"x-request-id": str(uuid.uuid4())})
            except requests.Timeout:
                time.sleep(2 ** i)
                continue
            if r.status_code == 429:
                time.sleep(int(r.headers.get("Retry-After", 60)))
                continue
            r.raise_for_status()
            return r.json()
        raise RuntimeError(f"GET {path} failed after {attempts} attempts")


class EtoroMarketData(EtoroHttp):
    def __init__(self, cfg: Config, session: requests.Session | None = None):
        super().__init__(cfg, session)
        self._ids: dict[str, int] = {}

    def instrument_id(self, symbol: str) -> int:
        if symbol not in self._ids:
            data = self.get(SEARCH_PATH, params={
                "internalSymbolFull": symbol,
                "fields": "instrumentId,internalSymbolFull,displayname",
                "pageSize": 5})
            item = next((i for i in data.get("items", [])
                         if i.get("internalSymbolFull") == symbol), None)
            if item is None:
                raise LookupError(f"{symbol}: no exact match on eToro")
            self._ids[symbol] = item["instrumentId"]
        return self._ids[symbol]

    def closes(self, symbol: str, interval: str, count: int) -> list[float]:
        """Closing prices, oldest -> newest. The last candle may still be in progress."""
        path = CANDLES_PATH.format(iid=self.instrument_id(symbol),
                                   interval=interval, count=count)
        groups = self.get(path).get("candles") or []
        candles = groups[0].get("candles", []) if groups else []
        return [float(c["close"]) for c in candles]


class EtoroDemoClient(EtoroHttp):
    def place_order(self, sug: TradeSuggestion, attempts: int = 3) -> dict:
        payload = {
            "action": "open",
            "transaction": sug.side,
            "symbol": sug.symbol,
            "orderType": "mkt",
            "leverage": sug.leverage,
            "amount": sug.amount_usd,
            "orderCurrency": "usd",
            "stopLossRate": sug.stop_loss_rate,
            "takeProfitRate": sug.take_profit_rate,
        }
        payload = {k: v for k, v in payload.items() if v is not None}
        headers = {"x-request-id": sug.request_id}  # same id on every retry

        for i in range(attempts):
            try:
                r = self.s.post(BASE_URL + DEMO_ORDERS_PATH, json=payload,
                                headers=headers, timeout=15)
            except requests.Timeout:
                time.sleep(2 ** i)
                continue
            if r.status_code == 429:  # shared limit: 20 requests / 60s
                time.sleep(int(r.headers.get("Retry-After", 60)))
                continue
            r.raise_for_status()
            return r.json()  # {"orderId", "referenceId", "token"} - accepted, NOT filled
        raise RuntimeError("Order submission failed after retries; check lookup by request_id.")

    def lookup_order(self, ack: dict) -> dict | None:
        """Look up by orderId, then referenceId (the API takes exactly one).
        Returns None while the order isn't visible yet (404 right after submit is common)."""
        for key in ("orderId", "referenceId"):
            if ack.get(key) is None:
                continue
            try:
                return self.get(DEMO_LOOKUP_PATH, params={key: ack[key]})
            except requests.HTTPError as e:
                if e.response is not None and e.response.status_code == 404:
                    continue
                raise
        return None

    def wait_for_outcome(self, ack: dict, timeout_s: int = 60) -> dict:
        deadline = time.time() + timeout_s
        while True:
            data = self.lookup_order(ack)
            if data is not None and data.get("status", {}).get("id") not in IN_FLIGHT:
                return data
            if time.time() > deadline:
                return data or {}
            time.sleep(2)


# --------------------------------------------------------------------------- #
# Strategies: where suggestions come from
# --------------------------------------------------------------------------- #
def sma(values: list[float], n: int) -> float:
    return sum(values[-n:]) / n


class Strategy(ABC):
    @abstractmethod
    def suggest(self) -> list[TradeSuggestion]: ...


class FileStrategy(Strategy):
    """Reads suggestions.json, e.g.
    [{"symbol": "AAPL", "side": "buy", "amount_usd": 100,
      "stop_loss_rate": 180.0, "take_profit_rate": 230.0, "rationale": "why"}]
    """

    def __init__(self, path: Path):
        self.path = path

    def suggest(self) -> list[TradeSuggestion]:
        if not self.path.exists():
            return []
        return [TradeSuggestion(source="file", **item)
                for item in json.loads(self.path.read_text())]


class RulesStrategy(Strategy):
    """Long-only SMA strategy over the allowlist.

    signal="cross": fast SMA crossed above slow SMA on the latest completed candle (rare).
    signal="trend": fast SMA is above slow SMA (frequent, noisier).
    Stop/take-profit are fixed percentages of the latest price.
    """

    def __init__(self, cfg: Config, data: EtoroMarketData, signal: str = "cross"):
        self.cfg, self.data, self.signal = cfg, data, signal

    def suggest(self) -> list[TradeSuggestion]:
        c, out = self.cfg, []
        for sym in sorted(c.allowed_symbols):
            try:
                closes = self.data.closes(sym, c.interval, c.candles)
            except Exception as e:
                print(f"{sym}: skipped ({e})")
                continue
            if len(closes) < c.sma_slow + 3:
                print(f"{sym}: skipped (only {len(closes)} candles)")
                continue
            price, hist = closes[-1], closes[:-1]   # last candle may be in progress
            fast, slow = sma(hist, c.sma_fast), sma(hist, c.sma_slow)
            pfast, pslow = sma(hist[:-1], c.sma_fast), sma(hist[:-1], c.sma_slow)
            fire = (pfast <= pslow and fast > slow) if self.signal == "cross" else fast > slow
            print(f"{sym}: price {price:.2f}  SMA{c.sma_fast} {fast:.2f}  "
                  f"SMA{c.sma_slow} {slow:.2f}  -> {'SIGNAL' if fire else 'no signal'}")
            if fire:
                out.append(TradeSuggestion(
                    symbol=sym, side="buy", amount_usd=c.order_usd,
                    stop_loss_rate=round(price * (1 - c.stop_loss_pct), 4),
                    take_profit_rate=round(price * (1 + c.take_profit_pct), 4),
                    rationale=(f"SMA{c.sma_fast} {fast:.2f} vs SMA{c.sma_slow} {slow:.2f} "
                               f"({self.signal} signal on {c.interval} candles)"),
                    ref_price=price, source="rules"))
        return out


class LLMStrategy(Strategy):
    """Asks Claude for ideas from price snapshots. Output is untrusted: it is parsed,
    forced to long-only with code-defined size, then goes through the same risk checks
    and human approval as everything else."""

    SYSTEM = (
        "You are a cautious trading analyst helping a human who reviews every idea. "
        "You are given price snapshots for an allowlist of stocks. Propose between 0 and 3 "
        "long (buy) ideas, using ONLY the symbols provided. Returning an empty list is "
        "perfectly valid and often right. For each idea give absolute stop_loss and "
        "take_profit prices based on the snapshot's last_price, and a short rationale that "
        "cites the data given. You cannot see news or fundamentals and must not claim to. "
        "Respond with ONLY a JSON array, no prose, no markdown fences. Item schema: "
        '{"symbol": str, "stop_loss": number, "take_profit": number, "rationale": str}'
    )

    def __init__(self, cfg: Config, data: EtoroMarketData,
                 ask: Callable[[str, str], str] | None = None):
        self.cfg, self.data = cfg, data
        self._ask = ask or self._ask_claude

    def _ask_claude(self, system: str, user: str) -> str:
        import anthropic  # lazy: only needed for this strategy
        client = anthropic.Anthropic()  # reads ANTHROPIC_API_KEY
        resp = client.messages.create(
            model=self.cfg.llm_model, max_tokens=1500, system=system,
            messages=[{"role": "user", "content": user}])
        return "".join(b.text for b in resp.content if b.type == "text")

    def _snapshot(self, sym: str) -> dict | None:
        c = self.cfg
        try:
            closes = self.data.closes(sym, c.interval, c.candles)
        except Exception as e:
            print(f"{sym}: skipped ({e})")
            return None
        if len(closes) < c.sma_slow + 3:
            return None
        pct = lambda n: round((closes[-1] / closes[-1 - n] - 1) * 100, 2)
        return {"symbol": sym, "interval": c.interval,
                "last_price": closes[-1],
                f"sma{c.sma_fast}": round(sma(closes, c.sma_fast), 4),
                f"sma{c.sma_slow}": round(sma(closes, c.sma_slow), 4),
                "change_5_candles_pct": pct(5), "change_20_candles_pct": pct(20),
                "last_30_closes": [round(x, 4) for x in closes[-30:]]}

    def suggest(self) -> list[TradeSuggestion]:
        snaps = [s for s in (self._snapshot(x) for x in sorted(self.cfg.allowed_symbols)) if s]
        if not snaps:
            return []
        try:
            raw = self._ask(self.SYSTEM, json.dumps(snaps))
        except Exception as e:  # no credits, bad key, network...: don't kill the run
            print(f"LLM call failed, no LLM suggestions: {e}")
            return []
        try:
            items = json.loads(re.sub(r"^```(?:json)?|```$", "", raw.strip(), flags=re.M).strip())
            assert isinstance(items, list)
        except Exception:
            print("LLM returned unparseable output; no suggestions.")
            return []

        prices = {s["symbol"]: s["last_price"] for s in snaps}
        out = []
        for it in items:
            try:
                sym = str(it["symbol"]).upper()
                if sym not in prices:
                    continue
                out.append(TradeSuggestion(
                    symbol=sym, side="buy", amount_usd=self.cfg.order_usd,
                    stop_loss_rate=float(it["stop_loss"]),
                    take_profit_rate=float(it["take_profit"]),
                    rationale=str(it.get("rationale", ""))[:400],
                    ref_price=prices[sym], source="llm"))
            except (KeyError, TypeError, ValueError):
                continue
        return out


class CompositeStrategy(Strategy):
    """Runs several strategies; keeps the first suggestion per (symbol, side)."""

    def __init__(self, *strategies: Strategy):
        self.strategies = strategies

    def suggest(self) -> list[TradeSuggestion]:
        seen, out = set(), []
        for st in self.strategies:
            for s in st.suggest():
                if (s.symbol, s.side) not in seen:
                    seen.add((s.symbol, s.side))
                    out.append(s)
        return out


# --------------------------------------------------------------------------- #
# Risk manager: deterministic code, not the model, enforces the limits
# --------------------------------------------------------------------------- #
class RiskManager:
    def __init__(self, cfg: Config, audit: AuditLog):
        self.cfg, self.audit = cfg, audit

    def violations(self, s: TradeSuggestion, pending_usd: float = 0.0,
                   pending_symbols: frozenset[str] = frozenset()) -> list[str]:
        c, v = self.cfg, []
        if s.symbol.upper() not in c.allowed_symbols:
            v.append(f"{s.symbol} not in allowlist")
        if s.side not in {"buy", "sellShort"}:
            v.append(f"unsupported side '{s.side}'")
        if not 0 < s.amount_usd <= c.max_order_usd:
            v.append(f"amount {s.amount_usd} outside (0, {c.max_order_usd}]")
        if s.leverage > c.max_leverage:
            v.append(f"leverage {s.leverage} > {c.max_leverage}")
        if (c.require_stop_loss or s.leverage > 1 or s.side == "sellShort") \
                and s.stop_loss_rate is None:
            v.append("stop loss required")

        if s.ref_price and s.stop_loss_rate is not None:
            sl, tp, ref = s.stop_loss_rate, s.take_profit_rate, s.ref_price
            long_ = s.side == "buy"
            if (long_ and not sl < ref) or (not long_ and not sl > ref):
                v.append(f"stop {sl} on wrong side of price {ref}")
            if tp is not None and ((long_ and not tp > ref) or (not long_ and not tp < ref)):
                v.append(f"take profit {tp} on wrong side of price {ref}")
            if abs(sl - ref) / ref > c.max_stop_distance_pct:
                v.append(f"stop more than {c.max_stop_distance_pct:.0%} from price")

        if c.one_trade_per_symbol_per_day and \
                (s.symbol in self.audit.symbols_submitted_today() or s.symbol in pending_symbols):
            v.append(f"already traded {s.symbol} today")

        spent = self.audit.submitted_today_usd() + pending_usd
        if spent + s.amount_usd > c.max_daily_usd:
            v.append(f"daily limit: {spent:.0f} spent + {s.amount_usd:.0f} > {c.max_daily_usd:.0f}")
        return v


# --------------------------------------------------------------------------- #
# Human approval gate (swap for Slack/Teams/push later)
# --------------------------------------------------------------------------- #
class ApprovalGate(ABC):
    @abstractmethod
    def approve(self, s: TradeSuggestion) -> bool: ...


class CliApproval(ApprovalGate):
    def approve(self, s: TradeSuggestion) -> bool:
        print(f"\n--- Proposed DEMO trade [{s.source or 'unknown'}] ---\n"
              f"{s.side.upper()} {s.symbol}  ${s.amount_usd:,.2f}  x{s.leverage}"
              f"   (ref price {s.ref_price})\n"
              f"Stop loss: {s.stop_loss_rate}   Take profit: {s.take_profit_rate}\n"
              + json.dumps([{"symbol": s.symbol, "side": s.side,
                             "amount_usd": s.amount_usd,
                             "stop_loss_rate": s.stop_loss_rate,
                             "take_profit_rate": s.take_profit_rate,
                             "ref_price": s.ref_price,
                             "rationale": s.rationale}]) + "\n"
              f"Why: {s.rationale or '(none given)'}")
        return input("Execute? [y/N] ").strip().lower() == "y"


# --------------------------------------------------------------------------- #
# Agent: orchestrates the pipeline
# --------------------------------------------------------------------------- #
class TradingAgent:
    def __init__(self, cfg: Config, strategy: Strategy, risk: RiskManager,
                 gate: ApprovalGate, audit: AuditLog,
                 client: EtoroDemoClient | None, dry_run: bool = False):
        self.cfg, self.strategy, self.risk = cfg, strategy, risk
        self.gate, self.audit, self.client, self.dry_run = gate, audit, client, dry_run

    def run_once(self) -> None:
        suggestions = self.strategy.suggest()[: self.cfg.max_orders_per_run]
        print(f"\n{len(suggestions)} suggestion(s).")
        pending_usd, pending_syms = 0.0, set()

        for s in suggestions:
            self.audit.write("suggested", **asdict(s))

            problems = self.risk.violations(s, pending_usd, frozenset(pending_syms))
            if problems:
                print(f"\nBLOCKED {s.side} {s.symbol} [{s.source}]: " + "; ".join(problems))
                self.audit.write("blocked", request_id=s.request_id, reasons=problems)
                continue

            if not self.gate.approve(s):
                self.audit.write("rejected_by_human", request_id=s.request_id)
                print("Skipped.")
                continue

            if self.dry_run:
                print("[dry-run] would submit; nothing sent.")
                self.audit.write("dry_run", request_id=s.request_id)
                continue

            if self._execute(s):
                pending_usd += s.amount_usd
                pending_syms.add(s.symbol)

    def _execute(self, s: TradeSuggestion) -> bool:
        try:
            ack = self.client.place_order(s)
            self.audit.write("submitted", request_id=s.request_id, symbol=s.symbol,
                             amount_usd=s.amount_usd, ack=ack)
            result = self.client.wait_for_outcome(ack)
        except Exception as e:  # keep the loop alive; the log has the details
            self.audit.write("error", request_id=s.request_id, error=repr(e))
            print(f"ERROR: {e!r}")
            return False

        if not result:
            self.audit.write("outcome_unknown", request_id=s.request_id, ack=ack)
            print("Order was ACCEPTED but its status isn't available yet. "
                  "Check the eToro app (virtual portfolio) before re-running.")
            return True

        status = result.get("status", {})
        self.audit.write("outcome", request_id=s.request_id, status=status,
                         positions=result.get("positionExecutions"))
        sid = status.get("id")
        if sid in FILLED:
            print(f"Filled. Positions: {result.get('positionExecutions')}")
        elif sid in REJECTED:
            print(f"Rejected: {status.get('errorCode')} {status.get('errorMessage')}")
        else:
            print(f"Still in flight (status {sid}); check later with {s.request_id}.")
        return True


# --------------------------------------------------------------------------- #
def build_strategy(name: str, cfg: Config, data: EtoroMarketData | None,
                   signal: str) -> Strategy:
    file_s = FileStrategy(cfg.suggestions_path)
    if name == "file":
        return file_s
    rules = RulesStrategy(cfg, data, signal)
    llm = LLMStrategy(cfg, data)
    return {"rules": rules, "llm": llm, "both": CompositeStrategy(rules, llm)}[name]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--strategy", choices=["file", "rules", "llm", "both"], default="rules")
    ap.add_argument("--signal", choices=["cross", "trend"], default="cross",
                    help="rules strategy: SMA crossover (rare) or fast>slow trend (frequent)")
    ap.add_argument("--dry-run", action="store_true", help="never call the trading API")
    ap.add_argument("--symbols", nargs="+", metavar="SYM",
                    help="override the allowlist/universe, e.g. --symbols AAPL VWRA.L")
    ap.add_argument("--check", action="store_true",
                    help="resolve symbols on eToro, print id and recent closes, then exit")
    args = ap.parse_args()

    cfg = Config(allowed_symbols=frozenset(s.upper() for s in args.symbols)) \
        if args.symbols else Config()

    if args.check:
        data = EtoroMarketData(cfg)
        for sym in sorted(cfg.allowed_symbols):
            try:
                closes = data.closes(sym, cfg.interval, 5)
                print(f"{sym}: instrumentId {data.instrument_id(sym)}, "
                      f"last closes {[round(x, 4) for x in closes[-3:]]}")
            except Exception as e:
                print(f"{sym}: NOT USABLE ({e})")
        return

    audit = AuditLog(cfg.audit_path)
    needs_keys = args.strategy != "file" or not args.dry_run
    data = EtoroMarketData(cfg) if needs_keys else None
    client = EtoroDemoClient(cfg) if not args.dry_run else None

    agent = TradingAgent(cfg, build_strategy(args.strategy, cfg, data, args.signal),
                         RiskManager(cfg, audit), CliApproval(), audit,
                         client, dry_run=args.dry_run)
    agent.run_once()


if __name__ == "__main__":
    main()
