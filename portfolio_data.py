"""Shared helpers for building current portfolio weights from the trade database."""

from collections.abc import Sequence
from math import isfinite
from pathlib import Path

import pandas as pd

from trade_store import DEFAULT_DATABASE_PATH, PortfolioPosition, get_portfolio_snapshot


YAHOO_EXCHANGE_SUFFIXES = {"XETRA": "DE", "MIL": "MI", "PA": "PA", "PARIS": "PA"}
YAHOO_SUFFIXES_TO_EXCHANGE = {"DE":"XETRA", "MI":"MIL", "PA": "PARIS"}


def load_portfolio_positions(
    database_path: str | Path = DEFAULT_DATABASE_PATH,
    client_name: str | None = None,
    account_name: str | None = None,
) -> tuple[PortfolioPosition, ...]:
    """Load the open positions using the same snapshot source as the screen."""
    return get_portfolio_snapshot(
        database_path,
        client_name=client_name,
        account_name=account_name,
    ).positions

def yahoo_symbol(instrument: PortfolioPosition) -> str:
    exchange = instrument.exchange.strip().upper()
    suffix = YAHOO_EXCHANGE_SUFFIXES.get(exchange)
    if suffix is None:
        raise ValueError(
            f"Unsupported Yahoo Finance exchange {instrument.exchange!r} "
            f"for {instrument.ticker}"
        )
    return f"{instrument.ticker.strip().upper()}.{suffix}"


def normalize_close_prices(
    close_prices: pd.DataFrame | pd.Series,
    symbols: Sequence[str],
) -> pd.DataFrame:
    """Return a Close frame with explicit Yahoo symbol columns, including one symbol."""
    if isinstance(close_prices, pd.Series):
        if len(symbols) != 1:
            raise ValueError("Yahoo Finance returned a single price series for multiple symbols")
        close_prices = close_prices.to_frame(name=symbols[0])
    if close_prices.empty:
        raise RuntimeError("Yahoo Finance returned no closing prices")

    missing_symbols = [symbol for symbol in symbols if symbol not in close_prices.columns]
    if missing_symbols:
        raise RuntimeError(
            "Yahoo Finance returned no closing price series for: "
            + ", ".join(missing_symbols)
        )
    return close_prices.loc[:, list(symbols)]


def market_values_from_close_prices(
    positions: tuple[PortfolioPosition, ...],
    close_prices: pd.DataFrame,
) -> dict[str, float]:
    """Calculate current EUR values from database share counts and latest closes."""
    if not positions:
        raise ValueError("No open portfolio positions were found in the database")

    position_symbols = [yahoo_symbol(position) for position in positions]
    symbols = list(dict.fromkeys(position_symbols))
    prices = normalize_close_prices(close_prices, symbols)
    values: dict[str, float] = {}
    for position, symbol in zip(positions, position_symbols, strict=True):
        valid_prices = prices[symbol].dropna()
        if valid_prices.empty:
            raise RuntimeError(f"Yahoo Finance returned no closing price for {symbol}")
        current_price = float(valid_prices.iloc[-1])
        if not isfinite(current_price) or current_price <= 0:
            raise ValueError(f"Yahoo Finance returned an invalid price for {symbol}")
        values[symbol] = values.get(symbol, 0.0) + current_price * float(position.shares)
    return values
