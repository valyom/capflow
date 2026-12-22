import argparse
import sys
import json 
from dataclasses import dataclass
from datetime import  date, datetime, timedelta 
from decimal import Decimal
from pathlib import Path
from typing import Callable, Literal, Mapping

from help_prints import GREEN, YELLOW, RED, CYAN, BOLD, RESET, pad_ansi
from i18n import configure_from_argv, tr
from portfolio_data import YAHOO_EXCHANGE_SUFFIXES, YAHOO_SUFFIXES_TO_EXCHANGE, yahoo_symbol
from prices import fetch_live_prices, fetch_order_indicators, fetch_quotes_with_change
from trade_store import (
    DEFAULT_DATABASE_PATH,
    PortfolioPosition,
    PortfolioSnapshot,
    Trade,
    add_instrument_reference,
    get_instrument_listings,
    get_instrument_references,
    get_latest_trades_by_ticker,
    get_portfolio_snapshot,
    get_trade_tickers,
    get_trades_by_ticker,
    get_trades_since,
    list_accounts,
    remove_instrument_reference,
)
 

DEFAULT_LATEST_DEPTH = 3
DEFAULT_LATEST_TICKERS = ("SMH", "EUNL")
DEFAULT_ALLOCATED_CASH_PATH = Path(__file__).resolve().parent / "cfg" / "allocated_cash.json"


@dataclass(frozen=True)
class PriceAndMetrics:
    price: Decimal
    ma20: Decimal
    dist20: Decimal
    atr14: Decimal
    atr_pct: Decimal


@dataclass(frozen=True)
class PendingOrder:
    ticker: str
    shares: Decimal
    price: Decimal
    exchange: str = ""
    currency: str = "EUR"

    @property
    def allocated(self) -> Decimal:
        return self.shares * self.price
 
def read_allocated_order_symbols(
    config_path: str | Path = DEFAULT_ALLOCATED_CASH_PATH,
) -> list[str]:
    path = Path(config_path)
    if not path.exists():
        return []
    config = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(config, dict):
        return []
    return [sym.strip() for sym, orders in config.items() if isinstance(orders, list) and sym.strip()]

def fetch_combined_live_prices(
    positions: tuple[PortfolioPosition, ...],
    extra_symbols: list[str] | None = None,
) -> dict[str, Decimal]:
    symbols = list(
        dict.fromkeys(
            [yahoo_symbol(pos) for pos in positions]
            + [s.strip() for s in (extra_symbols or []) if s and s.strip()]
        )
    )
    if not symbols:
        return {}
    raw_prices = fetch_live_prices(
        symbols,
        attempts=(("1d", "1m"), ("5d", "15m")),
        delay_sec=0.5,
        strict=False,
    )
    return {sym: Decimal(str(val)) for sym, val in raw_prices.items()}

def get_order_metrics(
    yf_tickers: list[str],
    live_prices_by_symbol: Mapping[str, Decimal] | None = None,
) -> dict[str, PriceAndMetrics]:
    float_live = (
        {sym: float(val) for sym, val in live_prices_by_symbol.items()}
        if live_prices_by_symbol
        else None
    )
    raw = fetch_order_indicators(list(yf_tickers), ma_mode="sma", live_prices=float_live)
    return {
        t: PriceAndMetrics(
            price=Decimal(str(vals[0])),
            ma20=Decimal(str(vals[1])),
            dist20=Decimal(str(vals[2])),
            atr14=Decimal(str(vals[3])),
            atr_pct=Decimal(str(vals[4])),
        )
        for t, vals in raw.items()
    }


def load_allocated_orders(
    config_path: str | Path = DEFAULT_ALLOCATED_CASH_PATH,
    live_prices_by_symbol: Mapping[str, Decimal] | None = None,
) -> dict[str, list[tuple[PriceAndMetrics | None, PendingOrder]]]:
    path = Path(config_path)
    if not path.exists():
        return {}
    config = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(config, dict):
        raise ValueError(f"{path}: allocated cash config must be a JSON object")

    exchange_by_ticker_suffixed = {
        t: YAHOO_SUFFIXES_TO_EXCHANGE.get(t.rsplit(".", 1)[1], "") if "." in t else ""
        for t in config.keys()
    }
    live_data = get_order_metrics(
        list(config.keys()),
        live_prices_by_symbol=live_prices_by_symbol,
    )

    orders_by_ticker: dict[str, list[tuple[PriceAndMetrics | None, PendingOrder]]] = {}
    for ticker_suffixed, orders in config.items():
        if not isinstance(orders, list):
            continue
        ticker = ticker_suffixed.split(".")[0].upper()
        ticker_key = ticker.casefold()
        orders_by_ticker.setdefault(ticker_key, [])
        for order in orders:
            shares = Decimal(str(order["shares"]))
            price = Decimal(str(order["price"]))
            curr = str(order.get("currency", "EUR")).upper()
            exch = exchange_by_ticker_suffixed.get(ticker_suffixed, "")
            orders_by_ticker[ticker_key].append(
                (live_data.get(ticker_suffixed), PendingOrder(ticker, shares, price, exch, curr))
            )
    return orders_by_ticker


def calculate_breakeven_pct(current_price: Decimal, average_price: Decimal) -> Decimal:
    if current_price <= 0:
        raise ValueError("current_price must be greater than zero")
    if current_price >= average_price:
        return Decimal(0)
    return (average_price - current_price) * 100 / current_price

def fetch_reference_quotes(
    symbols: list[str],
    live_prices_by_symbol: Mapping[str, Decimal] | None = None,
) -> dict[str, tuple[Decimal, Decimal]]:
    clean_symbols = list(dict.fromkeys(s.strip() for s in symbols if s and s.strip()))
    if not clean_symbols:
        return {}
    float_live = (
        {sym: float(val) for sym, val in live_prices_by_symbol.items()}
        if live_prices_by_symbol
        else None
    )
    raw = fetch_quotes_with_change(clean_symbols, live_prices=float_live)
    result: dict[str, tuple[Decimal, Decimal]] = {}
    for sym, (last_p, prev_p) in raw.items():
        price = Decimal(str(last_p))
        prev = Decimal(str(prev_p))
        chg_pct = ((price - prev) * Decimal(100) / prev) if prev > 0 else Decimal(0)
        result[sym] = (price, chg_pct)
    return result


def display_screen(
    prices_by_isin: Mapping[str, Decimal],
    database_path: str | Path = DEFAULT_DATABASE_PATH,
    write_output: Callable[..., None] = print,
    allocated_cash_path: str | Path = DEFAULT_ALLOCATED_CASH_PATH,
    snapshot: PortfolioSnapshot | None = None,
    reference_quotes: Mapping[str, tuple[Decimal, Decimal]] | None = None,
    references_by_listing: Mapping[tuple[str, str], tuple[str, ...]] | None = None,
    live_prices_by_symbol: Mapping[str, Decimal] | None = None,
    client_name: str | None = None,
    account_name: str | None = None,
) -> None:
    if snapshot is None:
        snapshot = get_portfolio_snapshot(database_path, client_name=client_name, account_name=account_name)

    show_orders = account_name is None or account_name.casefold() in ("t212", "all")
    allocated_orders_by_ticker = (
        load_allocated_orders(
            allocated_cash_path,
            live_prices_by_symbol=live_prices_by_symbol,
        )
        if show_orders
        else {}
    )
    allocated_cash_total = sum(
        (order.allocated for orders in allocated_orders_by_ticker.values() for _, order in orders),
        Decimal(0),
    )

    capitalization = Decimal(0)
    unrealized_profit_loss = Decimal(0)
    total_cost_basis = Decimal(0)
    position_rows = []

    for position in snapshot.positions:
        if position.isin not in prices_by_isin:
            raise ValueError(f"No latest price available for {position.ticker} ({position.isin})")
        price = prices_by_isin[position.isin]
        market_value = price * position.shares
        average_price = position.invested / position.shares
        gain = market_value - position.invested
        gain_percent = (gain * 100 / position.invested) if position.invested else Decimal(0)
        breakeven_percent = calculate_breakeven_pct(price, average_price)
        capitalization += market_value
        unrealized_profit_loss += gain
        total_cost_basis += position.invested
        position_rows.append((
            position, market_value, price, average_price, gain, gain_percent, breakeven_percent,
            tuple(
                references_by_listing.get(
                    (position.ticker.casefold(), position.exchange.strip().upper()),
                    references_by_listing.get((position.ticker.casefold(), ""), ()),
                )
            ) if references_by_listing else (),
        ))
    position_rows.sort(key=lambda r: r[1], reverse=True)

    equity = snapshot.cash + capitalization
    profit_loss = equity - snapshot.invested
    profit_loss_percent = (profit_loss * 100 / snapshot.invested) if snapshot.invested else Decimal(0)
    cash_weight = (snapshot.cash * 100 / equity) if equity else Decimal(0)
    free_cash = snapshot.cash - allocated_cash_total
    performance_invested = (
        profit_loss * 100 / (snapshot.invested - snapshot.cash)
        if (snapshot.invested - snapshot.cash)
        else Decimal(0)
    )

    scope_lbl = f" [{account_name.upper()}]" if account_name else (f" [{client_name}]" if client_name else " [ALL]")
    pl_col = GREEN if profit_loss >= 0 else RED
    unr_col = GREEN if unrealized_profit_loss >= 0 else RED

    write_output(f"{BOLD}=========================================================================={scope_lbl}{RESET}")
    write_output(f"Deposited         : {snapshot.invested:10.2f}")
    write_output(f"Withdrawn         : {snapshot.withdrawn:10.2f}")
    write_output(f"Commissions       : {YELLOW}{snapshot.commissions:10.2f}{RESET}")
    write_output(f"Equity            : {BOLD}{equity:10.2f}{RESET}")
    write_output(f"Invested          : {total_cost_basis:10.2f}")
    write_output(f"Market Cap        : {capitalization:10.2f}")
    write_output(f"Free Cash         : {free_cash:10.2f}")
    write_output(f"Allocated Cash    : {allocated_cash_total:10.2f}")
    write_output(f"Cash weight       : {cash_weight:9.2f}%")
    write_output(f"Unrealized P/L    : {unr_col}{unrealized_profit_loss:10.2f}{RESET}")
    write_output(f"PL                : {pl_col}{profit_loss:10.2f}{RESET}")
    write_output(f"PL %              : {pl_col}{profit_loss_percent:9.2f}%{RESET}")
    write_output(f"Performance inv.  : {pl_col}{performance_invested:9.2f}%{RESET}")

    if show_orders:
        write_output("")
        write_output(f"{BOLD}--- {tr('Активни лимитирани поръчки', 'Active Pending Orders')} ---{RESET}")
        write_output(
            f"{'Ticker':8s}{'Exch':8s}{'Alloc':>10s}{'Shares':>11s}"
            f"{'PPS':>9s}{'Now':>9s}{'Cur':>5s}"
            f"{'MA20 (Now%)':>16s}{'ATR(14)':>14s}"
            f"{'PPS vs Now':>17s}{'PPS vs MA20':>17s}"
        )
        for orders in allocated_orders_by_ticker.values():
            for live_data, order in orders:
                if live_data is not None and live_data.price > 0:
                    now_txt = f"{live_data.price:9.2f}"
                    ma20_txt = f"{live_data.ma20:.2f} ({live_data.dist20:+.1%})"
                    atr_txt = f"{live_data.atr14:.2f} ({live_data.atr_pct:.1%})"
                    diff_now_pct = (order.price - live_data.price) / live_data.price
                    diff_now_atr = (order.price - live_data.price) / live_data.atr14 if live_data.atr14 > 0 else Decimal("0")
                    raw_vs_now = f"{diff_now_pct:+.1%} ({diff_now_atr:+.1f} ATR)"
                    vs_now_txt = f"{GREEN}{raw_vs_now:>17s}{RESET}" if abs(diff_now_pct) <= Decimal("0.01") else f"{raw_vs_now:>17s}"
                    diff_ma_pct = (order.price - live_data.ma20) / live_data.ma20 if live_data.ma20 > 0 else Decimal("0")
                    diff_ma_atr = (order.price - live_data.ma20) / live_data.atr14 if live_data.atr14 > 0 else Decimal("0")
                    vs_ma_txt = f"{diff_ma_pct:+.1%} ({diff_ma_atr:+.1f} ATR)"
                else:
                    now_txt, ma20_txt, atr_txt, vs_now_txt, vs_ma_txt = f"{'N/A':>9s}", "N/A", "N/A", f"{'N/A':>17s}", "N/A"
                write_output(
                    f"{order.ticker:8s}{order.exchange:8s}{order.allocated:10.2f}"
                    f"{order.shares:11.4f}{order.price:9.3f}{now_txt}{order.currency:>5s}"
                    f"{ma20_txt:>16s}{atr_txt:>14s}{vs_now_txt}{vs_ma_txt:>17s}"
                )
        if not allocated_cash_total:
            write_output(tr("Няма чакащи поръчки.", "No pending orders."))

    write_output("")
    write_output(
        f"{BOLD}{'Ticker':10s} {'m.cap.':>10s} {'weight':>8s} {'price':>8s} "
        f"{'ref ticker':>12s} {'ref price (chg)':>19s} {'avg':>8s} "
        f"{'shares':>12s} {'invested':>10s} {'gain':>10s} "
        f"{'%':>7s} {'to breakeven':>13s}{RESET}"
    )
    for position, market_value, price, average_price, gain, gain_percent, breakeven_percent, reference_symbols in position_rows:
        position_weight = (market_value * 100 / capitalization) if capitalization else Decimal(0)
        reference_ticker_text = ",".join(reference_symbols) or "—"
        pos_sym = yahoo_symbol(position)
        pos_chg = reference_quotes[pos_sym][1] if (reference_quotes and pos_sym in reference_quotes) else None
        raw_price = f"{price:8.2f}"
        if pos_chg is None or pos_chg == 0:
            price_col = raw_price
        else:
            p_col = GREEN if pos_chg > 0 else RED
            price_col = f"{p_col}{raw_price}{RESET}"

        if reference_symbols:
            ref_parts = []
            for symbol in reference_symbols:
                if reference_quotes and symbol in reference_quotes:
                    ref_p, ref_chg = reference_quotes[symbol]
                    r_col = GREEN if ref_chg >= 0 else RED
                    ref_parts.append(f"{r_col}{ref_p:.2f} ({ref_chg:+.1f}%){RESET}")
                else:
                    ref_parts.append("N/A")
            reference_price_text = ",".join(ref_parts)
        else:
            reference_price_text = "—"

        g_col = GREEN if gain >= 0 else RED
        write_output(
            f"{position.ticker:10s} {market_value:10.2f} {position_weight:7.2f}% "
            f"{pad_ansi(price_col, 8, '>')} {reference_ticker_text:>12s} {pad_ansi(reference_price_text, 19, '>')} "
            f"{average_price:8.2f} {position.shares:12.8f} "
            f"{position.invested:10.2f} {g_col}{gain:10.2f}{RESET} "
            f"{g_col}{gain_percent:6.2f}%{RESET} {breakeven_percent:12.2f}%"
        )

    tot_pct = (unrealized_profit_loss * 100 / total_cost_basis) if total_cost_basis else Decimal(0)
    write_output("-" * 136)
    write_output(
        f"{BOLD}{'TOTAL':10s} {capitalization:10.2f} {'100.00%':>8s} {'':>8s} {'':>12s} {'':>19s} "
        f"{'':>8s} {'':>12s} {total_cost_basis:10.2f} {unr_col}{unrealized_profit_loss:10.2f}{RESET} "
        f"{unr_col}{tot_pct:6.2f}%{RESET}"
    )

def display_trades(
    ticker: str,
    database_path: str | Path = DEFAULT_DATABASE_PATH,
    write_output: Callable[..., None] = print,
    order: Literal["asc", "desc"] = "desc",
) -> list[Trade]:
    trades = get_trades_by_ticker(ticker, database_path)
    if not trades:
        write_output(f"No trades found for ticker {ticker}.")
        return trades

    write_output(f"Trades for {ticker} ({'oldest first' if order == 'asc' else 'newest first'}):")
    write_output(f"{'Date (UTC)':17s} {'Action':6s} {'Shares':>14s} {'Price':>12s} {'Total':>12s}")
    ordered_trades = trades if order == "asc" else reversed(trades)
    for trade in ordered_trades:
        action = "buy" if trade.shares > 0 else "sell"
        write_output(
            f"{trade.executed_at.strftime('%d.%m.%y %H:%M'):17s} {action:6s} "
            f"{abs(trade.shares):14.8f} {trade.price_per_share:12.4f} "
            f"{trade.total:12.2f}"
        )
    return trades


def display_latest_trades(
    tickers: tuple[str, ...] | list[str],
    depth: int = DEFAULT_LATEST_DEPTH,
    database_path: str | Path = DEFAULT_DATABASE_PATH,
    write_output: Callable[..., None] = print,
) -> None:
    trades_by_ticker = [
        (ticker, get_latest_trades_by_ticker(ticker, depth, database_path))
        for ticker in tickers
    ]
    if any(trades for _, trades in trades_by_ticker):
        _write_trade_header(write_output)

    for ticker, trades in trades_by_ticker:
        if not trades:
            write_output(f"No trades found for ticker {ticker}.")
            continue

        for trade in trades:
            _write_trade_row(ticker, trade, write_output)


def _write_trade_header(write_output: Callable[..., None]) -> None:
    write_output(
        f"{'Ticker':10s} {'Date (UTC)':17s} {'Action':6s} {'Shares':>14s} "
        f"{'Price':>12s} {'Total':>12s}"
    )


def _write_trade_row(
    ticker: str, trade: Trade, write_output: Callable[..., None]
) -> None:
    action = "buy" if trade.shares > 0 else "sell"
    write_output(
        f"{ticker:10s} {trade.executed_at.strftime('%d.%m.%y %H:%M'):17s} "
        f"{action:6s} {abs(trade.shares):14.8f} "
        f"{trade.price_per_share:12.4f} {trade.total:12.2f}"
    )


def display_trades_since(
    start: datetime,
    tickers: tuple[str, ...] | None = None,
    database_path: str | Path = DEFAULT_DATABASE_PATH,
    write_output: Callable[..., None] = print,
) -> None:
    trades = get_trades_since(start, tickers, database_path)
    if not trades:
        write_output(f"No trades found since {start.strftime('%d.%m.%y')}.")
        return

    _write_trade_header(write_output)
    for trade in trades:
        _write_trade_row(trade.ticker, trade, write_output)


def _resolve_listing_selector(
    selector: str, database_path: str | Path
):
    listings = get_instrument_listings(database_path)
    if "@" in selector:
        ticker, exchange = selector.rsplit("@", 1)
        if not ticker or not exchange:
            raise ValueError("Use TICKER@EXCHANGE, for example EUNL@XETRA.")
        matches = [
            listing for listing in listings
            if listing.ticker.casefold() == ticker.casefold()
            and listing.exchange.casefold() == exchange.casefold()
        ]
    else:
        ticker = selector
        matches = [
            listing for listing in listings
            if listing.ticker.casefold() == ticker.casefold()
        ]
    if len(matches) == 1:
        return matches[0]
    if not matches:
        raise ValueError(f"No instrument listing matches {selector!r}.")
    choices = ", ".join(
        f"{item.ticker}@{item.exchange or '(no exchange)'}" for item in matches
    )
    raise ValueError(f"Ambiguous listing {ticker!r}; specify one of: {choices}.")


def _yahoo_symbol_from_reference_selector(selector: str) -> str:
    if "@" not in selector:
        return selector.strip().upper()
    ticker, exchange = selector.rsplit("@", 1)
    if not ticker or not exchange:
        raise ValueError("Use REF_TICKER@EXCHANGE or a direct Yahoo symbol.")
    exchange_key = exchange.strip().upper()
    suffixes = {
        **YAHOO_EXCHANGE_SUFFIXES,
        "NYSE": "",
        "NASDAQ": "",
        "ARCA": "",
        "NYSEARCA": "",
    }
    if exchange_key not in suffixes:
        raise ValueError(f"Unsupported reference exchange {exchange!r}.")
    return f"{ticker.strip().upper()}{suffixes[exchange_key]}"


def _write_reference_list(
    database_path: str | Path,
    write_output: Callable[..., None],
) -> None:
    references = get_instrument_references(database_path)
    if not references:
        write_output("No reference instruments are configured.")
        return
    write_output("Configured reference instruments:")
    for (ticker, exchange), symbols in sorted(references.items()):
        listing = f"{ticker.upper()}@{exchange}" if exchange else ticker.upper()
        for symbol in symbols:
            write_output(f"{listing} -> {symbol}")

def print_screen_legend() -> None:
    print(f"\n{BOLD}=== {tr('ЛЕГЕНДА И КОМАНДИ В SCREEN', 'SCREEN LEGEND & COMMANDS')} ==={RESET}")
    print("-" * 92)
    print(f"{BOLD}1. {tr('CLI параметри при стартиране', 'CLI Startup Options')}:{RESET}")
    print(f"  {CYAN}--client NAME{RESET}          : {tr('Филтрира портфейла по име на клиент', 'Filters portfolio by client name')}")
    print(f"  {CYAN}--account NAME|all{RESET}     : {tr('Филтрира по акаунт или брокер (напр. T212, IBKR_JOINT)', 'Filters by account or broker (e.g. T212, IBKR_JOINT)')}")
    print(f"  {CYAN}--lang bg|en{RESET}           : {tr('Език на интерфейса (български или английски)', 'Interface display language (Bulgarian or English)')}")
    print(f"  {CYAN}--legend{RESET}               : {tr('Показва тази справка и излиза', 'Displays this reference and exits')}")

    print(f"\n{BOLD}2. {tr('Интерактивни команди в конзолата', 'Interactive Console Commands')}:{RESET}")
    print(f"  {CYAN}all{RESET}                    : {tr('Презарежда обобщението и таблиците за текущия филтър', 'Reloads summary and tables for current filter')}")
    print(f"  {CYAN}account [NAME|all]{RESET}     : {tr('Показва наличните акаунти или превключва между тях', 'Lists available accounts or switches between them')}")
    print(f"  {CYAN}risk [PERIOD]{RESET}          : {tr('Оценка на риска на текущия изглед (по подразбиране 1y)', 'Risk metrics for current view (default: 1y)')}")
    print(f"  {CYAN}import t212 FILE.csv{RESET}   : {tr('Импортира CSV отчет от Trading 212 директно в базата', 'Imports a Trading 212 CSV report directly into the DB')}")
    print(f"  {CYAN}import ibkr [PROFILE]{RESET}  : {tr('Тегли Flex отчет от IBKR за дългосрочния акаунт (IBKR_JOINT)', 'Fetches IBKR Flex report for the long-term account (IBKR_JOINT)')}")
    print(f"  {CYAN}list [TICKER]{RESET}          : {tr('Показва всички сделки за избран тикер', 'Lists all trades for a selected ticker')}")
    print(f"  {CYAN}latest [N] [TICKERS]{RESET}   : {tr('Последните N сделки (по подразбиране 3)', 'Latest N trades (default 3)')}")
    print(f"  {CYAN}since [DATE] [TICKERS]{RESET} : {tr('Сделки от дата насам (по подразбиране от понеделник)', 'Trades since date (default: current week Monday)')}")
    print(f"  {CYAN}ref list|add|remove{RESET}    : {tr('Управление на референтните Yahoo тикери (напр. URTH, SMH)', 'Manage reference Yahoo tickers (e.g. URTH, SMH)')}")
    print(f"  {CYAN}help / ?{RESET}               : {tr('Показва тази легенда вътре в интерактивния режим', 'Displays this legend inside interactive mode')}")
    print(f"  {CYAN}q{RESET}                      : {tr('Изход', 'Quit')}")

    print(f"\n{BOLD}3. {tr('Бележка за агрегацията', 'Aggregation Note')}:{RESET}")
    print(f"  • {tr('Позициите се обединяват по (ISIN, валута), вкл. след FOP трансфер (trade_import.py --transfer).', 'Positions are grouped by (ISIN, currency), including after FOP transfers (trade_import.py --transfer).')}")
    print("-" * 92)

def run_command_loop(
    prices_by_isin: dict[str, Decimal],
    database_path: str | Path = DEFAULT_DATABASE_PATH,
    read_input: Callable[[str], str] | None = None,
    write_output: Callable[..., None] = print,
    allocated_cash_path: str | Path = DEFAULT_ALLOCATED_CASH_PATH,
    references_by_listing: dict[tuple[str, str], tuple[str, ...]] | None = None,
    reference_quotes: dict[str, tuple[Decimal, Decimal]] | None = None,
    live_prices_by_symbol: dict[str, Decimal] | None = None,
    client_name: str | None = None,
    account_name: str | None = None,
) -> None:
    if read_input is None:
        read_input = input
    cur_client = client_name
    cur_account = account_name
    live_map: dict[str, Decimal] = dict(live_prices_by_symbol or {})

    while True:
        try:
            parts = read_input("Command (q/account/risk/import/list/latest/since/all/ref/help): ").split()
        except EOFError:
            write_output()
            return
        if not parts:
            continue
        command = parts[0].casefold()

        if command in ("q", "я") and len(parts) == 1:
            return
        if command in ("help", "?"):
            print_screen_legend()
            continue
        if command == "account":
            if len(parts) == 1:
                accs = list_accounts(database_path)
                write_output("Available accounts: " + (", ".join(f"{a.name} ({a.broker})" for a in accs) or "none"))
                continue
            sel = parts[1]
            cur_account = None if sel.casefold() == "all" else sel
            snap = get_portfolio_snapshot(database_path, client_name=cur_client, account_name=cur_account)
            missing = [p for p in snap.positions if p.isin not in prices_by_isin]
            if missing:
                fetched = fetch_combined_live_prices(tuple(missing))
                live_map.update(fetched)
                for p in missing:
                    sym = yahoo_symbol(p)
                    if sym not in fetched:
                        write_output(f"No latest price available for {p.ticker} ({p.isin})")
                        continue
                    prices_by_isin[p.isin] = fetched[sym]
            display_screen(
                prices_by_isin,
                database_path,
                write_output,
                allocated_cash_path,
                snapshot=snap,
                reference_quotes=reference_quotes,
                references_by_listing=references_by_listing,
                live_prices_by_symbol=live_map,
                client_name=cur_client,
                account_name=cur_account,
            )
            continue
        if command in ("all", "алл") and len(parts) == 1:
            display_screen(
                prices_by_isin,
                database_path,
                write_output,
                allocated_cash_path,
                reference_quotes=reference_quotes,
                references_by_listing=references_by_listing,
                live_prices_by_symbol=live_map,
                client_name=cur_client,
                account_name=cur_account,
            )
            continue
        if command == "risk":
            if len(parts) > 2:
                write_output("Usage: risk [PERIOD]  (e.g. risk, risk 6mo, risk 2y)")
                continue
            from estimates import analyze_portfolio_risk
            period = parts[1] if len(parts) == 2 else "1y"
            try:
                analyze_portfolio_risk(
                    period=period,
                    database_path=database_path,
                    section="risk",
                    client_name=cur_client,
                    account_name=cur_account,
                )
            except Exception as err:
                write_output(f"Risk calculation failed: {err}")
            continue
        if command == "import":
            from importers import IbkrFlexImporter, T212CsvImporter, persist_import_batch
            if len(parts) < 2 or parts[1].casefold() not in ("t212", "ibkr"):
                write_output("Usage: import t212 PATH.csv | import ibkr [FLEX_PROFILE]")
                continue
            broker = parts[1].casefold()
            try:
                if broker == "t212":
                    if len(parts) < 3:
                        write_output("Usage: import t212 PATH.csv")
                        continue
                    batch = T212CsvImporter().parse(Path(parts[2]))
                    ins, dup = persist_import_batch(batch, "T212", "T212", database_path=database_path)
                else:
                    prof = parts[2] if len(parts) >= 3 else None
                    batch = IbkrFlexImporter(profile_name=prof).parse(None)
                    ins, dup = persist_import_batch(batch, "IBKR", "IBKR_JOINT", database_path=database_path)
                write_output(f"Imported {ins} records; skipped {dup} duplicate(s).")
            except Exception as err:
                write_output(f"Import failed: {err}")
            continue
        if command == "list":
            if len(parts) == 1:
                tickers = get_trade_tickers(database_path)
                write_output("Available tickers: " + (", ".join(tickers) or "none"))
            elif len(parts) == 2:
                display_trades(parts[1].upper(), database_path, write_output)
            else:
                write_output("Usage: list [TICKER]")
            continue
        if command == "latest":
            depth = DEFAULT_LATEST_DEPTH
            rest = parts[1:]
            if rest and rest[0].isdigit():
                depth = int(rest[0])
                rest = rest[1:]
            if depth <= 0:
                write_output("Depth must be a positive integer.")
                continue
            target_tickers = [t.upper() for t in rest] if rest else list(DEFAULT_LATEST_TICKERS)
            display_latest_trades(target_tickers, depth, database_path, write_output)
            continue
        if command == "since":
            rest = parts[1:]
            start_dt: datetime | None = None
            if rest:
                for fmt in ("%Y-%m-%d", "%d.%m.%Y", "%d.%m.%y"):
                    try:
                        start_dt = datetime.strptime(rest[0], fmt)
                        rest = rest[1:]
                        break
                    except ValueError:
                        pass
            if start_dt is None:
                today = datetime.now()
                monday = today.date().fromordinal(today.date().toordinal() - today.weekday())
                start_dt = datetime(monday.year, monday.month, monday.day)
            filter_tickers = tuple(t.upper() for t in rest) if rest else None
            display_trades_since(start_dt, filter_tickers, database_path, write_output)
            continue
        if command == "ref":
            if len(parts) < 2 or parts[1].casefold() not in ("list", "add", "remove"):
                write_output("Usage: ref list | ref add LISTING REF_TICKER | ref remove LISTING REF_TICKER")
                continue
            sub = parts[1].casefold()
            if sub == "list":
                _write_reference_list(database_path, write_output)
                continue
            if len(parts) != 4:
                write_output(f"Usage: ref {sub} LISTING REF_TICKER")
                continue
            try:
                listing = _resolve_listing_selector(parts[2], database_path)
                ref_sym = _yahoo_symbol_from_reference_selector(parts[3])
                if sub == "add":
                    add_instrument_reference(listing.instrument_listing_id, ref_sym, database_path)
                    write_output(f"Added reference: {listing.ticker}@{listing.exchange} -> {ref_sym}")
                else:
                    remove_instrument_reference(listing.instrument_listing_id, ref_sym, database_path)
                    write_output(f"Removed reference: {listing.ticker}@{listing.exchange} -> {ref_sym}")
                if references_by_listing is not None:
                    references_by_listing.clear()
                    references_by_listing.update(get_instrument_references(database_path))
                if reference_quotes is not None and references_by_listing:
                    all_refs = list(dict.fromkeys(s for refs in references_by_listing.values() for s in refs))
                    reference_quotes.clear()
                    reference_quotes.update(fetch_reference_quotes(all_refs))
            except Exception as err:
                write_output(f"Reference error: {err}")
            continue

        write_output(f"Unknown command: {parts[0]}. Type 'help' for available commands.")

def main() -> None:
    configure_from_argv(sys.argv)
    parser = argparse.ArgumentParser(
        description=tr("Преглед на дългосрочен инвестиционен портфейл", "Long-term investment portfolio screen")
    )
    parser.add_argument("--client", default=None, help=tr("Филтър по клиент", "Filter by client name"))
    parser.add_argument("--account", default=None, help=tr("Филтър по акаунт/брокер (напр. T212, IBKR_JOINT)", "Filter by account/broker (e.g. T212, IBKR_JOINT)"))
    parser.add_argument("--legend", action="store_true", help=tr("Покажи легенда за командите", "Show command legend"))
    args = parser.parse_args()

    if args.legend:
        print_screen_legend()
        return

    snapshot = get_portfolio_snapshot(client_name=args.client, account_name=args.account)
    positions = snapshot.positions
    order_symbols = read_allocated_order_symbols()
    references_by_listing = get_instrument_references()
    reference_symbols = list(dict.fromkeys(
        symbol for refs in references_by_listing.values() for symbol in refs
    ))

    live_prices_by_symbol = fetch_combined_live_prices(
        positions,
        extra_symbols=order_symbols + reference_symbols,
    )

    prices_by_isin: dict[str, Decimal] = {}
    for position in positions:
        sym = yahoo_symbol(position)
        if sym not in live_prices_by_symbol:
            raise ValueError(f"No latest price available for {position.ticker} ({position.isin})")
        prices_by_isin[position.isin] = live_prices_by_symbol[sym]

    pos_symbols = [yahoo_symbol(pos) for pos in positions]
    quote_symbols = list(dict.fromkeys(pos_symbols + reference_symbols))
    reference_quotes = fetch_reference_quotes(
        quote_symbols,
        live_prices_by_symbol=live_prices_by_symbol,
    ) 

    display_screen(
        prices_by_isin,
        snapshot=snapshot,
        reference_quotes=reference_quotes,
        references_by_listing=references_by_listing,
        live_prices_by_symbol=live_prices_by_symbol,
        client_name=args.client,
        account_name=args.account,
    )
    run_command_loop(
        prices_by_isin,
        references_by_listing=references_by_listing,
        reference_quotes=reference_quotes,
        live_prices_by_symbol=live_prices_by_symbol,
        client_name=args.client,
        account_name=args.account,
    )


if __name__ == "__main__":
    main()