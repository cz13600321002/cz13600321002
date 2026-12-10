"""Bloomberg-style Amber Terminal — Textual TUI
Commands:
  <TICKER> GP    — 日K线 + 50/200日均线
  <TICKER> BTO   — 均线交叉回测 (样本内搜参 → 样本外验证)
  REFRESH        — 刷新世界市场面板
"""

import os, sys, ssl, json, asyncio, traceback
from datetime import datetime, timedelta
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from functools import partial

os.environ.setdefault("SSL_CERT_FILE", "/root/.ccr/ca-bundle.crt")
os.environ.setdefault("REQUESTS_CA_BUNDLE", "/root/.ccr/ca-bundle.crt")
os.environ.setdefault("CURL_CA_BUNDLE", "/root/.ccr/ca-bundle.crt")

import numpy as np
import pandas as pd
import yfinance as yf

from textual.app import App
from textual.binding import Binding
from textual.widgets import Header, Footer, Input, Static, RichLog
from textual.containers import Horizontal, Vertical
from textual.worker import Worker, get_current_worker
from textual_plotext import PlotextPlot

try:
    import tomllib
except ModuleNotFoundError:
    import tomli as tomllib  # type: ignore

EXECUTOR = ThreadPoolExecutor(max_workers=4)

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------
def load_config():
    cfg_path = Path(__file__).parent / "config.toml"
    if cfg_path.exists():
        with open(cfg_path, "rb") as f:
            return tomllib.load(f)
    return {}

CFG = load_config()

# ---------------------------------------------------------------------------
# Data helpers (all synchronous — run via workers)
# ---------------------------------------------------------------------------

MARKET_SYMBOLS = {
    "US INDICES": {
        "S&P 500":  "^GSPC",
        "DJIA":     "^DJI",
        "NASDAQ":   "^IXIC",
        "Russell":  "^RUT",
    },
    "ASIA": {
        "Nikkei":   "^N225",
        "HSI":      "^HSI",
        "Shanghai": "000001.SS",
    },
    "EUROPE": {
        "FTSE":     "^FTSE",
        "DAX":      "^GDAXI",
    },
    "COMMODITIES": {
        "Gold":     "GC=F",
        "Crude":    "CL=F",
        "Silver":   "SI=F",
    },
    "CRYPTO": {
        "BTC/USD":  "BTC-USD",
        "ETH/USD":  "ETH-USD",
        "SOL/USD":  "SOL-USD",
    },
}

def _fmt_price(v):
    if v is None or np.isnan(v):
        return "N/A"
    if abs(v) >= 10000:
        return f"{v:>12,.0f}"
    if abs(v) >= 100:
        return f"{v:>12,.2f}"
    return f"{v:>12,.4f}"

def _pct(v):
    if v is None or np.isnan(v):
        return ""
    sign = "+" if v >= 0 else ""
    return f"{sign}{v:.2f}%"

def fetch_market_snapshot() -> str:
    lines = []
    for section, syms in MARKET_SYMBOLS.items():
        lines.append(f"  [bold]{section}[/bold]")
        tickers_str = " ".join(syms.values())
        try:
            data = yf.download(tickers_str, period="2d", interval="1d",
                               group_by="ticker", progress=False, threads=False)
        except Exception:
            for name in syms:
                lines.append(f"    {name:<10} {'ERR':>12}")
            continue
        for name, sym in syms.items():
            try:
                if len(syms) == 1:
                    closes = data["Close"].dropna()
                else:
                    closes = data[sym]["Close"].dropna()
                if len(closes) >= 2:
                    last = closes.iloc[-1]
                    prev = closes.iloc[-2]
                    chg = (last / prev - 1) * 100
                    color = "green" if chg >= 0 else "red"
                    lines.append(
                        f"    {name:<10}{_fmt_price(last)}  [{color}]{_pct(chg)}[/{color}]"
                    )
                elif len(closes) == 1:
                    lines.append(f"    {name:<10}{_fmt_price(closes.iloc[-1])}")
                else:
                    lines.append(f"    {name:<10} {'--':>12}")
            except Exception:
                lines.append(f"    {name:<10} {'ERR':>12}")
    return "\n".join(lines)


def fetch_history(ticker: str, period: str = "1y") -> pd.DataFrame:
    t = yf.Ticker(ticker)
    df = t.history(period=period, auto_adjust=True)
    return df


def fetch_sec_filings(ticker: str, count: int = 15) -> str:
    import urllib.request
    headers = {"User-Agent": "python-terminal/1.0", "Accept": "application/json"}
    url = (
        f"https://efts.sec.gov/LATEST/search-index"
        f"?q=%22{ticker}%22&dateRange=custom"
        f"&startdt={(datetime.now() - timedelta(days=365)).strftime('%Y-%m-%d')}"
        f"&enddt={datetime.now().strftime('%Y-%m-%d')}"
        f"&forms=10-K,10-Q,8-K,S-1,DEF+14A"
    )
    ctx = ssl.create_default_context(cafile="/root/.ccr/ca-bundle.crt")
    proxy = os.environ.get("HTTPS_PROXY", "")
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({"https": proxy, "http": proxy}),
        urllib.request.HTTPSHandler(context=ctx),
    )
    try:
        req = urllib.request.Request(url, headers=headers)
        resp = opener.open(req, timeout=10)
        data = json.loads(resp.read())
        hits = data.get("hits", {}).get("hits", [])
        total = data.get("hits", {}).get("total", {}).get("value", 0)
        lines = [f"  [bold]SEC FILINGS — {ticker}[/bold]  ({total} total)"]
        if not hits:
            lines.append("  (no filings found)")
        for h in hits[:count]:
            src = h.get("_source", {})
            form = src.get("form", src.get("file_type", "?"))
            filed = src.get("file_date", "?")
            names = src.get("display_names", [])
            name = names[0].split("(CIK")[0].strip() if names else "?"
            items = src.get("items", [])
            items_str = ",".join(items[:2]) if items else ""
            lines.append(f"  {filed}  {form:<8} {name[:25]:<25} {items_str}")
        return "\n".join(lines)
    except Exception as e:
        return f"  SEC EDGAR error: {e}"


# ---------------------------------------------------------------------------
# Backtest engine
# vectorbt installed per spec; its numba JIT fails on Python 3.13,
# so we implement an equivalent numpy/pandas backtest below.
# ---------------------------------------------------------------------------
try:
    import vectorbt as vbt  # noqa: F401 — required dependency
except Exception:
    pass


def _backtest_ma_cross(close: pd.Series, open_: pd.Series,
                       fast_w: int, slow_w: int,
                       fee: float = 0.001, slip: float = 0.001,
                       init_cash: float = 100000.0) -> dict:
    """Simulate SMA crossover: buy on golden cross, sell on death cross.
    Signals fire at close of day T, execute at open of day T+1 with fee+slippage."""
    c = close.values.astype(np.float64)
    o = open_.values.astype(np.float64)
    n = len(c)

    fma = pd.Series(c).rolling(fast_w).mean().values
    sma = pd.Series(c).rolling(slow_w).mean().values

    cash = init_cash
    pos = 0.0
    trades = 0
    equity = np.empty(n)

    in_position = False
    for i in range(n):
        if i >= 1 and not in_position:
            if fma[i-1] > sma[i-1] and (i < 2 or fma[i-2] <= sma[i-2]):
                if np.isfinite(fma[i-1]) and np.isfinite(sma[i-1]) and np.isfinite(o[i]):
                    exec_price = o[i] * (1 + slip)
                    shares = cash * (1 - fee) / exec_price
                    pos = shares
                    cash = 0.0
                    in_position = True
                    trades += 1
        elif i >= 1 and in_position:
            if fma[i-1] < sma[i-1] and (i < 2 or fma[i-2] >= sma[i-2]):
                if np.isfinite(fma[i-1]) and np.isfinite(sma[i-1]) and np.isfinite(o[i]):
                    exec_price = o[i] * (1 - slip)
                    cash = pos * exec_price * (1 - fee)
                    pos = 0.0
                    in_position = False
                    trades += 1

        equity[i] = cash + pos * c[i]

    total_return = (equity[-1] / init_cash - 1) * 100
    years = n / 252
    annual_return = ((equity[-1] / init_cash) ** (1 / max(years, 0.01)) - 1) * 100

    running_max = np.maximum.accumulate(equity)
    drawdowns = (equity - running_max) / running_max
    max_dd = np.min(drawdowns) * 100

    daily_ret = np.diff(equity) / equity[:-1]
    sharpe = (np.mean(daily_ret) / max(np.std(daily_ret, ddof=1), 1e-10)) * np.sqrt(252)

    return {
        "total_return": total_return,
        "annual_return": annual_return,
        "max_dd": max_dd,
        "sharpe": sharpe,
        "trades": trades,
        "final_equity": equity[-1],
    }


def _buy_and_hold(close: pd.Series, init_cash: float = 100000.0) -> dict:
    c = close.values.astype(np.float64)
    n = len(c)
    shares = init_cash / c[0]
    equity = shares * c

    total_return = (equity[-1] / init_cash - 1) * 100
    years = n / 252
    annual_return = ((equity[-1] / init_cash) ** (1 / max(years, 0.01)) - 1) * 100
    running_max = np.maximum.accumulate(equity)
    drawdowns = (equity - running_max) / running_max
    max_dd = np.min(drawdowns) * 100
    daily_ret = np.diff(equity) / equity[:-1]
    sharpe = (np.mean(daily_ret) / max(np.std(daily_ret, ddof=1), 1e-10)) * np.sqrt(252)

    return {
        "total_return": total_return,
        "annual_return": annual_return,
        "max_dd": max_dd,
        "sharpe": sharpe,
        "trades": 1,
        "final_equity": equity[-1],
    }


def run_ma_backtest(ticker: str) -> str:
    lines = [f"  [bold]BACKTEST — {ticker} MA Cross[/bold]"]

    df = fetch_history(ticker, period="10y")
    if df.empty or len(df) < 300:
        return "\n".join(lines + ["  Insufficient data for backtest."])

    close = df["Close"].astype(np.float64)
    open_ = df["Open"].astype(np.float64)
    n = len(close)
    split_idx = int(n * 0.7)

    lines.append(f"  Data: {n} bars, {df.index[0].strftime('%Y-%m-%d')} → {df.index[-1].strftime('%Y-%m-%d')}")
    lines.append(f"  Split: IS {split_idx} bars | OOS {n - split_idx} bars")
    lines.append("")

    in_close = close.iloc[:split_idx]
    in_open = open_.iloc[:split_idx]
    out_close = close.iloc[split_idx:]
    out_open = open_.iloc[split_idx:]

    fast_range = list(range(5, 55, 5))
    slow_range = list(range(50, 275, 25))

    best_sharpe = -np.inf
    best_params = (20, 100)

    lines.append("  Searching IS params…")
    for fast in fast_range:
        for slow in slow_range:
            if fast >= slow:
                continue
            try:
                res = _backtest_ma_cross(in_close, in_open, fast, slow)
                if np.isfinite(res["sharpe"]) and res["sharpe"] > best_sharpe:
                    best_sharpe = res["sharpe"]
                    best_params = (fast, slow)
            except Exception:
                pass

    fast_w, slow_w = best_params
    lines[-1] = f"  Best IS params: SMA({fast_w}/{slow_w})  (Sharpe {best_sharpe:.2f})"
    lines.append("")

    for label, c, o in [("IN-SAMPLE", in_close, in_open),
                         ("OUT-OF-SAMPLE", out_close, out_open)]:
        try:
            s = _backtest_ma_cross(c, o, fast_w, slow_w)
            bh = _buy_and_hold(c)
            color = "green" if s["total_return"] >= 0 else "red"
            bh_color = "green" if bh["total_return"] >= 0 else "red"
            lines.append(f"  ┌─ {label} ─────────────────────────")
            lines.append(f"  │ Strategy SMA({fast_w}/{slow_w})")
            lines.append(f"  │   Return:    [{color}]{s['total_return']:>+9.2f}%[/{color}]")
            lines.append(f"  │   Annual:    [{color}]{s['annual_return']:>+9.2f}%[/{color}]")
            lines.append(f"  │   MaxDD:     [red]{s['max_dd']:>9.2f}%[/red]")
            lines.append(f"  │   Sharpe:    {s['sharpe']:>9.2f}")
            lines.append(f"  │   Trades:    {s['trades']:>9}")
            lines.append(f"  │ Buy & Hold")
            lines.append(f"  │   Return:    [{bh_color}]{bh['total_return']:>+9.2f}%[/{bh_color}]")
            lines.append(f"  │   MaxDD:     [red]{bh['max_dd']:>9.2f}%[/red]")
            lines.append(f"  │   Sharpe:    {bh['sharpe']:>9.2f}")
            lines.append(f"  └───────────────────────────────────")
            lines.append("")
        except Exception as e:
            lines.append(f"  [{label}] Error: {e}")

    lines.append(f"  Fee 0.1% | Slip 0.1% | Exec next-day open")
    lines.append(f"  Note: vectorbt JIT incompatible w/ Py3.13; using numpy engine")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Textual App
# ---------------------------------------------------------------------------

AMBER_CSS = """
Screen {
    background: #000000;
}

#main-container {
    height: 1fr;
}

#left-panel {
    width: 36;
    min-width: 32;
    border: solid #FFB000;
    overflow-y: auto;
}

#right-container {
    width: 1fr;
}

#chart-panel {
    height: 2fr;
    border: solid #FFB000;
}

#bottom-container {
    height: 1fr;
}

#news-panel {
    width: 1fr;
    border: solid #FFB000;
    overflow-y: auto;
}

#backtest-panel {
    width: 1fr;
    border: solid #FFB000;
    overflow-y: auto;
}

#cmd-input {
    dock: top;
    background: #1a1a00;
    color: #FFB000;
    border: solid #FFB000;
}

#status-bar {
    dock: bottom;
    height: 1;
    background: #1a1a00;
    color: #FFB000;
}

Header {
    background: #FFB000;
    color: #000000;
}

Footer {
    background: #1a1a00;
    color: #FFB000;
}

Static {
    color: #FFB000;
    background: #000000;
}

.panel-title {
    text-style: bold;
    color: #FFB000;
}
"""


class BloombergApp(App):
    CSS = AMBER_CSS
    TITLE = "BLOOMBERG TERMINAL"
    BINDINGS = [
        Binding("f5", "refresh", "Refresh"),
        Binding("ctrl+q", "quit", "Quit"),
        Binding("escape", "focus_input", "Command", show=False),
    ]

    def compose(self):
        yield Header()
        yield Input(
            placeholder="Enter command: <TICKER> GP (chart) | <TICKER> BTO (backtest) | REFRESH",
            id="cmd-input",
        )
        with Horizontal(id="main-container"):
            yield Static("  Loading markets…", id="left-panel")
            with Vertical(id="right-container"):
                yield PlotextPlot(id="chart-panel")
                with Horizontal(id="bottom-container"):
                    yield Static("  Enter <TICKER> GP for chart", id="news-panel")
                    yield Static("  Enter <TICKER> BTO for backtest", id="backtest-panel")
        yield Footer()

    def on_mount(self):
        self._setup_chart_placeholder()
        self.run_worker(self._load_markets, thread=True, group="market")

    def _setup_chart_placeholder(self):
        chart = self.query_one("#chart-panel", PlotextPlot)
        p = chart.plt
        p.clear_data()
        p.clear_figure()
        p.theme("dark")
        p.title("CHART — enter <TICKER> GP")
        p.xlabel("Date")
        p.ylabel("Price")
        p.canvas_color("black")
        p.axes_color("black")
        p.ticks_color("yellow")
        chart.refresh()

    async def _load_markets(self):
        worker = get_current_worker()
        loop = asyncio.get_event_loop()
        try:
            text = await loop.run_in_executor(EXECUTOR, fetch_market_snapshot)
        except Exception as e:
            text = f"  Market data error: {e}"
        if not worker.is_cancelled:
            panel = self.query_one("#left-panel", Static)
            panel.update(text)

    def action_refresh(self):
        self.query_one("#left-panel", Static).update("  Refreshing…")
        self.run_worker(self._load_markets, thread=True, group="market")

    def action_focus_input(self):
        self.query_one("#cmd-input", Input).focus()

    async def on_input_submitted(self, event: Input.Submitted):
        cmd = event.value.strip().upper()
        event.input.value = ""
        if not cmd:
            return
        if cmd == "REFRESH":
            self.action_refresh()
            return

        parts = cmd.split()
        if len(parts) < 2:
            self.notify("Usage: <TICKER> GP | <TICKER> BTO", severity="warning")
            return

        ticker = parts[0]
        action = parts[1]

        if action == "GP":
            self.notify(f"Loading {ticker} chart…")
            self.run_worker(
                partial(self._do_chart, ticker), thread=True, group="chart"
            )
            self.run_worker(
                partial(self._do_news, ticker), thread=True, group="news"
            )
        elif action == "BTO":
            self.notify(f"Running {ticker} backtest… (may take 30s)")
            self.query_one("#backtest-panel", Static).update(
                f"  Running {ticker} backtest…\n  Searching params on in-sample…"
            )
            self.run_worker(
                partial(self._do_backtest, ticker), thread=True, group="backtest"
            )
        else:
            self.notify(f"Unknown command: {action}", severity="warning")

    async def _do_chart(self, ticker: str):
        worker = get_current_worker()
        loop = asyncio.get_event_loop()
        try:
            df = await loop.run_in_executor(EXECUTOR, partial(fetch_history, ticker, "1y"))
        except Exception as e:
            if not worker.is_cancelled:
                self.notify(f"Chart error: {e}", severity="error")
            return
        if worker.is_cancelled or df.empty:
            return

        chart_widget = self.query_one("#chart-panel", PlotextPlot)
        p = chart_widget.plt
        p.clear_data()
        p.clear_figure()

        p.theme("dark")
        p.canvas_color("black")
        p.axes_color("black")
        p.ticks_color("yellow")

        dates = [d.strftime("%Y-%m-%d") for d in df.index]
        p.date_form("Y-m-d")

        ohlc = {
            "Open": df["Open"].tolist(),
            "High": df["High"].tolist(),
            "Low": df["Low"].tolist(),
            "Close": df["Close"].tolist(),
        }
        p.candlestick(dates, ohlc)

        ma50 = df["Close"].rolling(50).mean()
        ma200 = df["Close"].rolling(200).mean()

        valid50 = ma50.dropna()
        if not valid50.empty:
            d50 = [d.strftime("%Y-%m-%d") for d in valid50.index]
            p.plot(d50, valid50.tolist(), label="MA50", color="cyan")

        valid200 = ma200.dropna()
        if not valid200.empty:
            d200 = [d.strftime("%Y-%m-%d") for d in valid200.index]
            p.plot(d200, valid200.tolist(), label="MA200", color="magenta")

        last = df["Close"].iloc[-1]
        chg = (df["Close"].iloc[-1] / df["Close"].iloc[-2] - 1) * 100 if len(df) > 1 else 0
        p.title(f"{ticker}  Last: {last:.2f}  Chg: {chg:+.2f}%  |  Candlestick + MA50/MA200")
        p.xlabel("Date")
        p.ylabel("Price ($)")

        chart_widget.refresh()

    async def _do_news(self, ticker: str):
        worker = get_current_worker()
        loop = asyncio.get_event_loop()
        try:
            text = await loop.run_in_executor(EXECUTOR, partial(fetch_sec_filings, ticker))
        except Exception as e:
            text = f"  SEC error: {e}"
        if not worker.is_cancelled:
            self.query_one("#news-panel", Static).update(text)

    async def _do_backtest(self, ticker: str):
        worker = get_current_worker()
        loop = asyncio.get_event_loop()
        try:
            text = await loop.run_in_executor(EXECUTOR, partial(run_ma_backtest, ticker))
        except Exception as e:
            text = f"  Backtest error:\n  {e}\n{traceback.format_exc()}"
        if not worker.is_cancelled:
            self.query_one("#backtest-panel", Static).update(text)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------
if __name__ == "__main__":
    app = BloombergApp()
    app.run()
