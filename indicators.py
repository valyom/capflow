from __future__ import annotations

import argparse
from dataclasses import dataclass
import datetime
from typing import Literal

import pandas as pd

MAMode = Literal["ema", "sma", "hybrid"]


@dataclass(frozen=True)
class IndicatorSnapshot:
    """Единен DTO контейнер за всички технически индикатори и динамични етикети."""
    ma_mode: MAMode
    price: float

    # Стойности на пълзящите средни (20, 50, 200)
    ma20: float
    ma50: float
    ma200: float

    # Динамични етикети за конзолен печат
    lbl20: str
    lbl50: str
    lbl200: str
    summary: str

    # Дистанции на цената спрямо пълзящите средни (напр. 0.035 за +3.5%)
    dist20: float
    dist50: float
    dist200: float

    # Волатилност и импулс
    atr14: float
    atr5: float
    atr_pct: float
    atr_ratio: float
    rsi14: float
    rel_vol20: float

@dataclass(frozen=True)
class EqualWeightBreadthDTO:
    day_diff_pct: float
    ratio_vs_ma20_pct: float
    eq_above_ma20: bool
    ma20_label: str



def add_ma_argument(parser: argparse.ArgumentParser, default: MAMode = "hybrid") -> None:
    """Добавя унифициран --ma аргумент към ArgumentParser."""
    parser.add_argument(
        "--ma",
        choices=["ema", "sma", "hybrid"],
        default=default,
        help="Режим на пълзящите средни: ema (по подразбиране), sma или hybrid (EMA20 + SMA50 + SMA200)",
    )


def calc_ma_series(close: pd.Series, period: int, kind: Literal["ema", "sma"] = "ema") -> pd.Series:
    """Изчислява EMA (adjust=False) или SMA върху ценова серия."""
    if kind == "sma":
        return close.rolling(window=period, min_periods=min(period, 50)).mean()
        #return close.rolling(window=period).mean()
    return close.ewm(span=period, adjust=False).mean()


def calc_rsi_series(close: pd.Series, period: int = 14) -> pd.Series:
    """Изчислява стандартен Wilder RSI(14) с ewm(alpha=1/period, adjust=False)."""
    delta = close.diff()
    gain = delta.clip(lower=0).ewm(alpha=1 / period, adjust=False).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1 / period, adjust=False).mean()
    rs = gain / loss.replace(0, pd.NA)
    return 100.0 - (100.0 / (1.0 + rs))


def calc_atr_series(high: pd.Series, low: pd.Series, close: pd.Series, period: int = 14) -> pd.Series:
    """Изчислява стандартен ATR(period) чрез пълзяща средна на True Range."""
    prev_close = close.shift(1)
    tr = pd.concat(
        [
            high - low,
            (high - prev_close).abs(),
            (low - prev_close).abs(),
        ],
        axis=1,
    ).max(axis=1)
    return tr.rolling(window=period).mean()


def compute_indicators(df: pd.DataFrame, ma_mode: MAMode = "ema") -> IndicatorSnapshot | None:
    """
    Попълва единен IndicatorSnapshot DTO върху стандартен OHLCV DataFrame.
    Връща None, ако историята е недостатъчна или данните са невалидни.
    """
    if df is None or df.empty:
        return None

    clean_df = df.dropna(subset=["Open", "High", "Low", "Close", "Volume"])
    if len(clean_df) < 21:
        return None

    high = clean_df["High"]
    low = clean_df["Low"]
    close = clean_df["Close"]
    volume = clean_df["Volume"]

    curr_p = float(close.iloc[-1])
    if curr_p <= 0:
        return None

    # 1. Пълзящи средни според избрания режим (ema / sma / hybrid)
    if ma_mode == "sma":
        k20, k50, k200 = "sma", "sma", "sma"
        lbl20, lbl50, lbl200 = "SMA20", "SMA50", "SMA200"
    elif ma_mode == "hybrid":
        k20, k50, k200 = "ema", "sma", "sma"
        lbl20, lbl50, lbl200 = "EMA20", "SMA50", "SMA200"
    else:
        k20, k50, k200 = "ema", "ema", "ema"
        lbl20, lbl50, lbl200 = "EMA20", "EMA50", "EMA200"

    ma20 = float(calc_ma_series(close, 20, k20).iloc[-1])
    ma50 = float(calc_ma_series(close, 50, k50).iloc[-1])
    ma200 = float(calc_ma_series(close, 200, k200).iloc[-1])

    dist20 = (curr_p / ma20 - 1.0) if ma20 > 0 else 0.0
    dist50 = (curr_p / ma50 - 1.0) if ma50 > 0 else 0.0
    dist200 = (curr_p / ma200 - 1.0) if ma200 > 0 else 0.0

    # 2. ATR(14), ATR(5) и ATR Ratio
    atr14 = float(calc_atr_series(high, low, close, 14).iloc[-1])
    atr5 = float(calc_atr_series(high, low, close, 5).iloc[-1])
    if pd.isna(atr14) or atr14 <= 0:
        return None

    atr_pct = atr14 / curr_p
    atr_ratio = (atr5 / atr14) if not pd.isna(atr5) else 1.0

    # 3. RSI(14)
    rsi_val = float(calc_rsi_series(close, 14).iloc[-1])
    rsi14 = 50.0 if pd.isna(rsi_val) else rsi_val

    # 4. Относителен обем спрямо последните 20 предходни дни
    avg_vol20 = float(volume.iloc[-21:-1].mean()) if len(volume) >= 21 else float(volume.mean())
    rel_vol20 = (float(volume.iloc[-1]) / avg_vol20) if avg_vol20 > 0 else 1.0

    return IndicatorSnapshot(
        ma_mode=ma_mode,
        price=curr_p,
        ma20=ma20,
        ma50=ma50,
        ma200=ma200,
        lbl20=lbl20,
        lbl50=lbl50,
        lbl200=lbl200,
        summary=f"{lbl20}/{lbl50}/{lbl200}",
        dist20=dist20,
        dist50=dist50,
        dist200=dist200,
        atr14=atr14,
        atr5=atr5,
        atr_pct=atr_pct,
        atr_ratio=atr_ratio,
        rsi14=rsi14,
        rel_vol20=rel_vol20,
    )

def is_futures_roll_window(d: datetime.date) -> bool:
    """Връща True от третия петък (Triple Witching) до понеделника след него в 3/6/9/12."""
    if d.month not in (3, 6, 9, 12):
        return False
    first_day = datetime.date(d.year, d.month, 1)
    first_friday_day = 1 + (4 - first_day.weekday()) % 7
    third_friday = datetime.date(d.year, d.month, first_friday_day + 14)
    return third_friday <= d <= third_friday + datetime.timedelta(days=3)

def compute_futures_change(
    daily_df: pd.DataFrame,
    live_price: float,
    roll_gap_pct: float = 0.35,
) -> tuple[float, bool]:
    """
    Връща (change_ratio, is_roll), където change_ratio е десетична промяна (напр. 0.0042 за +0.42%).
    При роловър прозорец в 3/6/9/12 и скок между prev Close и Open >= roll_gap_pct
    изчислява промяната спрямо Open на новия контракт вместо спрямо Close на стария.
    """
    if len(daily_df) < 2:
        return 0.0, False

    today_open = float(daily_df["Open"].iloc[-1])
    prev_close = float(daily_df["Close"].iloc[-2])
    bar_date = pd.Timestamp(daily_df.index[-1]).date()

    open_gap_pct = abs(today_open / prev_close - 1.0) * 100.0 if prev_close > 0 else 0.0
    is_roll = is_futures_roll_window(bar_date) and open_gap_pct >= roll_gap_pct

    base_price = today_open if (is_roll and today_open > 0) else prev_close
    chg_ratio = (live_price / base_price - 1.0) if base_price > 0 else 0.0
    return chg_ratio, is_roll 

def compute_close_indicators(close: pd.Series, ma_mode: MAMode = "ema") -> IndicatorSnapshot | None:
    """
    Попълва IndicatorSnapshot DTO само върху ценова серия Close
    (удобно за макро индикатори, индекси и фючърси без OHLCV).
    """
    if close is None or close.empty:
        return None

    clean_close = close.dropna()
    if len(clean_close) < 21:
        return None

    curr_p = float(clean_close.iloc[-1])
    if curr_p <= 0:
        return None

    if ma_mode == "sma":
        k20, k50, k200 = "sma", "sma", "sma"
        lbl20, lbl50, lbl200 = "SMA20", "SMA50", "SMA200"
    elif ma_mode == "hybrid":
        k20, k50, k200 = "ema", "sma", "sma"
        lbl20, lbl50, lbl200 = "EMA20", "SMA50", "SMA200"
    else:
        k20, k50, k200 = "ema", "ema", "ema"
        lbl20, lbl50, lbl200 = "EMA20", "EMA50", "EMA200"

    ma20 = float(calc_ma_series(clean_close, 20, k20).iloc[-1])
    ma50 = float(calc_ma_series(clean_close, 50, k50).iloc[-1])
    ma200 = float(calc_ma_series(clean_close, 200, k200).iloc[-1])

    rsi_val = float(calc_rsi_series(clean_close, 14).iloc[-1])
    rsi14 = 50.0 if pd.isna(rsi_val) else rsi_val

    return IndicatorSnapshot(
        ma_mode=ma_mode,
        price=curr_p,
        ma20=ma20,
        ma50=ma50,
        ma200=ma200,
        lbl20=lbl20,
        lbl50=lbl50,
        lbl200=lbl200,
        summary=f"{lbl20}/{lbl50}/{lbl200}",
        dist20=(curr_p / ma20 - 1.0) if ma20 > 0 else 0.0,
        dist50=(curr_p / ma50 - 1.0) if ma50 > 0 else 0.0,
        dist200=(curr_p / ma200 - 1.0) if ma200 > 0 else 0.0,
        atr14=0.0,
        atr5=0.0,
        atr_pct=0.0,
        atr_ratio=1.0,
        rsi14=rsi14,
        rel_vol20=1.0,
    )

def compute_equal_weight_breadth(
    eq_close: pd.Series,
    cap_close: pd.Series,
    ma_mode: MAMode = "ema",
    span: int = 20,
) -> EqualWeightBreadthDTO | None:
    """
    Изчислява ширина на участие между равно претеглен (eq) и cap-weight (cap) ETF.
    Връща None при недостатъчна подравнена история.
    """
    aligned = pd.concat(
        [eq_close.dropna().rename("eq"), cap_close.dropna().rename("cap")],
        axis=1,
    ).dropna()
    if len(aligned) < span + 1:
        return None

    eq_prev, eq_last = float(aligned["eq"].iloc[-2]), float(aligned["eq"].iloc[-1])
    cap_prev, cap_last = float(aligned["cap"].iloc[-2]), float(aligned["cap"].iloc[-1])
    if eq_prev <= 0 or cap_prev <= 0 or cap_last <= 0:
        return None

    eq_day = (eq_last / eq_prev - 1.0) * 100.0
    cap_day = (cap_last / cap_prev - 1.0) * 100.0
    day_diff_pct = eq_day - cap_day

    ma_kind: Literal["ema", "sma"] = "sma" if ma_mode == "sma" else "ema"
    ma20_label = "SMA20" if ma_kind == "sma" else "EMA20"

    ratio = aligned["eq"] / aligned["cap"]
    ratio_ma = float(calc_ma_series(ratio, span, ma_kind).iloc[-1])
    ratio_vs_ma20_pct = (float(ratio.iloc[-1]) / ratio_ma - 1.0) * 100.0 if ratio_ma > 0 else 0.0

    eq_ma = float(calc_ma_series(aligned["eq"], span, ma_kind).iloc[-1])
    eq_above_ma20 = eq_last >= eq_ma

    return EqualWeightBreadthDTO(
        day_diff_pct=day_diff_pct,
        ratio_vs_ma20_pct=ratio_vs_ma20_pct,
        eq_above_ma20=eq_above_ma20,
        ma20_label=ma20_label,
    )

def ma_labels(ma_mode: MAMode = "ema") -> tuple[str, str, str]:
    """Връща етикетите (lbl20, lbl50, lbl200) за даден режим без нужда от данни."""
    if ma_mode == "sma":
        return ("SMA20", "SMA50", "SMA200")
    if ma_mode == "hybrid":
        return ("EMA20", "SMA50", "SMA200")
    return ("EMA20", "EMA50", "EMA200")