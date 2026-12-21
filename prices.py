from __future__ import annotations

import asyncio
import time
import pandas as pd
import yfinance as yf
import datetime
 

from indicators import compute_indicators



def fetch_futures_daily_bars(
    symbols: list[str],
    period: str = "1y",
) -> dict[str, pd.DataFrame]:
    """Връща {symbol: DataFrame[['Open', 'Close']]} с auto_adjust=False за непрекъснати фючърси."""
    clean_syms = list(dict.fromkeys(s.strip() for s in symbols if s and s.strip()))
    if not clean_syms:
        return {}

    raw = yf.download(
        tickers=clean_syms if len(clean_syms) > 1 else clean_syms[0],
        period=period,
        interval="1d",
        auto_adjust=False,
        progress=False,
        group_by="ticker",
        threads=False,
    )
    if raw is None or raw.empty:
        return {}

    result: dict[str, pd.DataFrame] = {}
    for sym in clean_syms:
        if isinstance(raw.columns, pd.MultiIndex):
            if sym not in raw.columns.get_level_values(0):
                continue
            sub = raw[sym]
        else:
            sub = raw
        if {"Open", "Close"}.issubset(sub.columns):
            clean = sub[["Open", "Close"]].dropna(subset=["Open", "Close"])
            if not clean.empty:
                result[sym] = clean
    return result

def _fetch_live_quotes(
    symbols: list[str],
    attempts: tuple[tuple[str, str], ...],
    delay_sec: float,
    strict: bool,
) -> dict[str, tuple[float, bool | None]]:
    unique_syms = list(dict.fromkeys(s.strip() for s in symbols if s and s.strip()))
    if not unique_syms:
        return {}

    quotes: dict[str, tuple[float, bool | None]] = {}
    last_err: Exception | None = None

    for idx, (period, interval) in enumerate(attempts):
        missing = [s for s in unique_syms if s not in quotes]
        if not missing:
            break
        try:
            raw = yf.download(
                tickers=missing,
                period=period,
                interval=interval,
                auto_adjust=False,
                progress=False,
                threads=False,
            )
            if raw is not None and not raw.empty and "Close" in raw:
                for sym in missing:
                    data = raw
                    if isinstance(raw.columns, pd.MultiIndex):
                        for level in range(raw.columns.nlevels):
                            if sym in raw.columns.get_level_values(level):
                                data = raw.xs(sym, axis=1, level=level, drop_level=True)
                                break
                        else:
                            continue

                    closes = data["Close"]
                    opens = data["Open"] if "Open" in data.columns else None
                    if isinstance(closes, pd.DataFrame):
                        if sym in closes.columns:
                            closes = closes[sym]
                        elif len(closes.columns) == 1:
                            closes = closes.iloc[:, 0]
                        else:
                            continue
                    if isinstance(opens, pd.DataFrame):
                        if sym in opens.columns:
                            opens = opens[sym]
                        elif len(opens.columns) == 1:
                            opens = opens.iloc[:, 0]
                        else:
                            opens = None

                    valid_closes = closes.dropna()
                    if valid_closes.empty or float(valid_closes.iloc[-1]) <= 0:
                        continue

                    is_green_bar = None
                    if opens is not None:
                        bars = pd.concat(
                            [opens.rename("Open"), closes.rename("Close")], axis=1
                        ).dropna()
                        if not bars.empty:
                            try:
                                last_date = bars.index[-1].date()
                                latest_day = bars.loc[
                                    [index.date() == last_date for index in bars.index]
                                ]
                            except AttributeError:
                                latest_day = bars.iloc[[-1]]
                            is_green_bar = (
                                float(latest_day["Close"].iloc[-1])
                                >= float(latest_day["Open"].iloc[0])
                            )

                    quotes[sym] = (float(valid_closes.iloc[-1]), is_green_bar)
        except Exception as err:
            last_err = err

        if len(quotes) < len(unique_syms) and idx < len(attempts) - 1:
            time.sleep(delay_sec)

    if strict and len(quotes) < len(unique_syms):
        missing_str = ", ".join(s for s in unique_syms if s not in quotes)
        raise RuntimeError(f"Yahoo Finance returned no price data for: {missing_str}") from last_err

    return quotes


def fetch_live_prices(
    symbols: list[str],
    attempts: tuple[tuple[str, str], ...] = (("1d", "1m"), ("5d", "15m")),
    delay_sec: float = 0.6,
    strict: bool = False,
) -> dict[str, float]:
    """
    Пакетно теглене на последни цени с каскаден fallback (1d/1m -> 5d/15m),
    вдъхновен от screen.py (работи надеждно и през уикенда / извън сесия).
    """
    quotes = _fetch_live_quotes(symbols, attempts, delay_sec, strict)
    return {symbol: price for symbol, (price, _) in quotes.items()}


def fetch_live_prices_with_bar_directions(
    symbols: list[str],
    attempts: tuple[tuple[str, str], ...] = (("1d", "1m"), ("5d", "15m")),
    delay_sec: float = 0.6,
) -> dict[str, tuple[float, bool | None]]:
    """Връща интрадей цена и посоката на дневния бар от едно и също изтегляне."""
    return _fetch_live_quotes(symbols, attempts, delay_sec, strict=False)


async def fetch_live_prices_async(
    symbols: list[str],
    attempts: tuple[tuple[str, str], ...] = (("1d", "1m"), ("1d", "1m"), ("5d", "15m")),
    delay_sec: float = 0.8,
    strict: bool = True,
) -> dict[str, float]:
    """Асинхронна обвивка за screen.py върху същия надежден механизъм."""
    return await asyncio.to_thread(fetch_live_prices, symbols, attempts, delay_sec, strict)

def fetch_close_history(
    symbols: list[str],
    period: str = "1y",
    interval: str = "1d",
    auto_adjust: bool = True,
    ffill: bool = True,
) -> pd.DataFrame:
    """
    Тегли таблица с цени на затваряне (Close), като винаги връща чист DataFrame
    с имена на колоните, равни на тикерите (без MultiIndex).
    """
    unique_syms = list(dict.fromkeys(s.strip() for s in symbols if s and s.strip()))
    if not unique_syms:
        return pd.DataFrame()

    raw = yf.download(
        tickers=unique_syms,
        period=period,
        interval=interval,
        auto_adjust=auto_adjust,
        progress=False,
    )
    if raw is None or raw.empty or "Close" not in raw:
        return pd.DataFrame()

    close_df = raw["Close"]
    if isinstance(close_df, pd.Series):
        close_df = close_df.to_frame(name=unique_syms[0])
    elif isinstance(close_df.columns, pd.MultiIndex):
        close_df.columns = close_df.columns.get_level_values(0)

    return close_df.ffill() if ffill else close_df

def fetch_latest_close(
    symbols: list[str],
    period: str = "5d",
    interval: str = "15m",
) -> dict[str, float]:
    """Връща последната налична цена (Close) за всеки тикер от интрадей серия."""
    df = fetch_close_history(symbols, period=period, interval=interval, auto_adjust=False)
    if df.empty:
        return {}
    result: dict[str, float] = {}
    for sym in df.columns:
        valid = df[sym].dropna()
        if not valid.empty:
            result[sym] = float(valid.iloc[-1])
    return result

def fetch_quotes_with_change(
    symbols: list[str],
    attempts: tuple[tuple[str, str], ...] = (("1d", "1m"), ("5d", "15m")),
    delay_sec: float = 0.6,
    live_prices: dict[str, float] | None = None,
) -> dict[str, tuple[float, float]]:
    unique_syms = list(dict.fromkeys(s.strip() for s in symbols if s and s.strip()))
    if not unique_syms:
        return {}

    if live_prices is not None:
        live_map = {sym: float(live_prices[sym]) for sym in unique_syms if sym in live_prices}
        missing = [sym for sym in unique_syms if sym not in live_map]
        if missing:
            live_map.update(
                fetch_live_prices(missing, attempts=attempts, delay_sec=delay_sec, strict=False)
            )
    else:
        live_map = fetch_live_prices(
            unique_syms, attempts=attempts, delay_sec=delay_sec, strict=False
        )
    if not live_map:
        return {}

    hist_df = fetch_close_history(
        list(live_map.keys()), period="5d", interval="1d", auto_adjust=False, ffill=False
    )

    result: dict[str, tuple[float, float]] = {}
    for sym, live_p in live_map.items():
        prev_close = live_p
        if not hist_df.empty and sym in hist_df.columns:
            valid = hist_df[sym].dropna()
            if len(valid) >= 2:
                # Ако последният дневен бар е от днес (текуща сесия), предходното затваряне е iloc[-2].
                # Ако последният дневен бар е от вчера (преди отваряне), предходното затваряне е iloc[-2] спрямо него,
                # но по-сигурно: проверяваме дали цената на iloc[-1] съвпада с live_p (вече затворена сесия).
                last_bar_date = valid.index[-1].date()
                today_utc = pd.Timestamp.utcnow().date()
                if last_bar_date == today_utc:
                    prev_close = float(valid.iloc[-2])
                else:
                    # Сесията за днес още не е започнала; live_p е от последната приключила сесия,
                    # затова нейното предходно затваряне е iloc[-2].
                    prev_close = float(valid.iloc[-2])
            elif len(valid) == 1:
                prev_close = float(valid.iloc[-1])

        result[sym] = (live_p, prev_close)

    return result


def fetch_upcoming_earnings(
    symbols: list[str],
    within_days: int = 14,
    delay_sec: float = 0.2,
) -> dict[str, tuple[datetime.date, int]]:
    """
    Връща {symbol: (earnings_date, days_left)} за тикери с предстоящ отчет
    в следващите `within_days` дни.
    """
    unique_syms = list(dict.fromkeys(s.strip().upper() for s in symbols if s and s.strip()))
    if not unique_syms:
        return {}

    alerts: dict[str, tuple[datetime.date, int]] = {}
    today = datetime.date.today()

    for idx, sym in enumerate(unique_syms):
        try:
            cal = yf.Ticker(sym).calendar
            if isinstance(cal, dict) and "Earnings Date" in cal:
                edates = cal["Earnings Date"]
                if not isinstance(edates, list):
                    edates = [edates]
                for d in edates:
                    ed = d.date() if hasattr(d, "date") else datetime.date.fromisoformat(str(d)[:10])
                    days_left = (ed - today).days
                    if 0 <= days_left <= within_days:
                        alerts[sym] = (ed, days_left)
                        break
        except Exception:
            pass
        if idx < len(unique_syms) - 1 and delay_sec > 0:
            time.sleep(delay_sec)

    return alerts

def fetch_order_indicators(
    symbols: list[str],
    ma_mode: str = "sma",
    live_prices: dict[str, float] | None = None,
) -> dict[str, tuple[float, float, float, float, float]]:
    """
    Връща {symbol: (live_or_close_price, ma20, dist20, atr14, atr_pct)}.
    Дневните MA20 и ATR(14) се смятат от 1y/1d историята, а Now и
    процентните отстояния (dist20, atr_pct) се смятат спрямо live_prices[symbol].
    """
    clean_syms = list(dict.fromkeys(s.strip() for s in symbols if s and s.strip()))
    if not clean_syms:
        return {}

    raw = yf.download(
        clean_syms if len(clean_syms) > 1 else clean_syms[0],
        period="1y",
        interval="1d",
        auto_adjust=True,
        progress=False,
        group_by="ticker",
        threads=False,
    )
    if raw is None or raw.empty:
        return {}

    result: dict[str, tuple[float, float, float, float, float]] = {}
    for sym in clean_syms:
        if isinstance(raw.columns, pd.MultiIndex):
            if sym not in raw.columns.get_level_values(0):
                continue
            sub_df = raw[sym].dropna(subset=["Close"])
        else:
            sub_df = raw.dropna(subset=["Close"])

        if sub_df.empty:
            continue

        ind = compute_indicators(sub_df, ma_mode=ma_mode)
        if ind is None:
            continue

        ma20 = float(ind.ma20)
        atr14 = float(ind.atr14)
        ext_price = live_prices.get(sym) if live_prices else None
        curr_price = float(ext_price) if (ext_price is not None and ext_price > 0) else float(sub_df["Close"].iloc[-1])

        dist20 = ((curr_price - ma20) / ma20) if ma20 > 0 else 0.0
        atr_pct = (atr14 / curr_price) if curr_price > 0 else 0.0
        result[sym] = (curr_price, ma20, dist20, atr14, atr_pct)
    return result

def fetch_symbol_calendar_dates(symbol: str) -> list[tuple[str, datetime.date]]:
    """
    Чете всички полета с 'Date' в името от yf.Ticker(symbol).calendar без специфичен парсинг.
    Връща списък от (етикет_на_полето, дата). Хвърля изключение при мрежова грешка.
    """
    sym = symbol.strip().upper()
    if not sym:
        return []

    cal = yf.Ticker(sym).calendar
    if not isinstance(cal, dict):
        return []

    events: list[tuple[str, datetime.date]] = []
    seen: set[tuple[str, datetime.date]] = set()
    for key, raw_val in cal.items():
        if "date" not in str(key).casefold() or raw_val is None:
            continue
        values = raw_val if isinstance(raw_val, (list, tuple)) else [raw_val]
        for item in values:
            if item is None:
                continue
            ev_date = (
                item.date()
                if hasattr(item, "date")
                else datetime.date.fromisoformat(str(item)[:10])
            )
            pair = (str(key).strip(), ev_date)
            if pair not in seen:
                seen.add(pair)
                events.append(pair)

    events.sort(key=lambda pair: pair[1])
    return events    