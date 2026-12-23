import argparse
from dataclasses import dataclass
import pandas as pd
import numpy as np 
import yfinance as yf

@dataclass(frozen=True)
class HB3RConfig:
    min_price: float = 20.0
    max_price: float = 130.0 #120.0
    min_atr_pct: float = 4.0
    max_atr_pct: float = 8.5 #7.5
    min_rel_vol: float = 0.3 # 1.3
    min_close_pos: float = 0.65
    max_range_25d_pct: float = 55.0
    stop_atr_mult: float = 1.5
    target_r: float = 3.0
    risk_usd: float = 30.0
    min_shares: int = 2


def compute_atr14(df: pd.DataFrame) -> pd.Series:
    prev_close = df["Close"].shift(1)
    tr = pd.concat(
        [
            df["High"] - df["Low"],
            (df["High"] - prev_close).abs(),
            (df["Low"] - prev_close).abs(),
        ],
        axis=1,
    ).max(axis=1)
    return tr.rolling(14).mean()


def evaluate_hb3r(
    ticker: str,
    df: pd.DataFrame,
    regime_score: int,
    cfg: HB3RConfig = HB3RConfig(),
) -> dict:
    """Оценява дневни OHLCV данни (колони Open, High, Low, Close, Volume) за режим hb3r."""
    if regime_score < 4:
        return {
            "ticker": ticker,
            "signal": False,
            "reason": f"Режимът е {regime_score}/5 (hb3r иска поне 4/5)",
        }

    clean = df.dropna(subset=["Open", "High", "Low", "Close", "Volume"])
    if len(clean) < 50:
        return {"ticker": ticker, "signal": False, "reason": "Недостатъчна история (<50 бара)"}

    last = clean.iloc[-1]
    price = float(last["Close"])
    high = float(last["High"])
    low = float(last["Low"])
    vol = float(last["Volume"])

    atr14 = float(compute_atr14(clean).iloc[-1])
    atr_pct = (atr14 / price) * 100.0

    avg_vol20 = float(clean["Volume"].iloc[-21:-1].mean())
    rel_vol = vol / avg_vol20 if avg_vol20 > 0 else 0.0

    bar_span = high - low
    close_pos = (price - low) / bar_span if bar_span > 0 else 0.0

    high_25 = float(clean["High"].iloc[-25:].max())
    low_25 = float(clean["Low"].iloc[-25:].min())
    range_25d_pct = ((high_25 - low_25) / low_25) * 100.0 if low_25 > 0 else 999.0

    sma20 = float(clean["Close"].rolling(20).mean().iloc[-1])
    sma50 = float(clean["Close"].rolling(50).mean().iloc[-1])

    checks = [
        (cfg.min_price <= price <= cfg.max_price, f"Цена {price:.2f}$ извън {cfg.min_price:.0f}–{cfg.max_price:.0f}$"),
        (cfg.min_atr_pct <= atr_pct <= cfg.max_atr_pct, f"ATR% {atr_pct:.1f}% извън {cfg.min_atr_pct:.1f}%–{cfg.max_atr_pct:.1f}%"),
        (rel_vol >= cfg.min_rel_vol, f"Обем {rel_vol:.2f}x < {cfg.min_rel_vol:.1f}x"),
        (close_pos >= cfg.min_close_pos, f"Затваряне в бара {close_pos * 100:.0f}% < {cfg.min_close_pos * 100:.0f}%"),
        (range_25d_pct <= cfg.max_range_25d_pct, f"25д диапазон {range_25d_pct:.1f}% > {cfg.max_range_25d_pct:.1f}%"),
        (price > sma20 and price > sma50, f"Под средните (SMA20={sma20:.2f}, SMA50={sma50:.2f})"),
    ]

    for passed, fail_msg in checks:
        if not passed:
            return {"ticker": ticker, "signal": False, "price": round(price, 2), "reason": fail_msg}

    entry = round(high + 0.05, 2)
    stop_dist = cfg.stop_atr_mult * atr14
    sl = round(entry - stop_dist, 2)
    risk_per_share = entry - sl
    qty = int(cfg.risk_usd // risk_per_share) if risk_per_share > 0 else 0

    if qty < cfg.min_shares:
        return {
            "ticker": ticker,
            "signal": False,
            "price": round(price, 2),
            "reason": f"Обем {qty} акц. < минимум {cfg.min_shares} при 1R={cfg.risk_usd:.0f}$",
        }

    tp = round(entry + cfg.target_r * risk_per_share, 2)
    return {
        "ticker": ticker,
        "signal": True,
        "entry": entry,
        "sl": sl,
        "tp": tp,
        "qty": qty,
        "risk_usd": round(qty * risk_per_share, 2),
        "atr_pct": round(atr_pct, 1),
        "rel_vol": round(rel_vol, 2),
        "note": f"hb3r | G{regime_score}/5 | 1R={cfg.risk_usd:.0f}$ | ATR {atr_pct:.1f}% обем {rel_vol:.1f}x, time stop 8-10д",
    }


def _extract_ticker_df(data: pd.DataFrame, ticker: str, single_mode: bool) -> pd.DataFrame:
    if data is None or data.empty:
        return pd.DataFrame()
    if single_mode or not isinstance(data.columns, pd.MultiIndex):
        return data
    for level in range(data.columns.nlevels):
        if ticker in data.columns.get_level_values(level):
            return data.xs(ticker, axis=1, level=level, drop_level=True)
    return pd.DataFrame()

def slice_history(df: pd.DataFrame, as_of: str | None = None, bars_back: int = 0) -> pd.DataFrame:
    """Изчиства MultiIndex/NaN и прилага --as-of или --bars-back върху вече изтеглен DataFrame."""
    if df is None or df.empty:
        return pd.DataFrame()
    if isinstance(df.columns, pd.MultiIndex):
        if "Close" in df.columns.get_level_values(0):
            df = df.droplevel(1, axis=1)
        else:
            df = df.droplevel(0, axis=1)
    df = df.dropna(subset=["Open", "High", "Low", "Close", "Volume"])
    if as_of:
        df = df.loc[:as_of]
    elif bars_back > 0:
        df = df.iloc[:-bars_back]
    return df


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Swing Breakout Scanner")
    parser.add_argument(
            "--tickers",
            nargs="+",
            metavar="TICKER",
            help="Скрийнинг на списък от тикери в компактна таблица (изисква --strategy)",
        )
    
    args = parser.parse_args()
    detail_tickers = list(dict.fromkeys(t.upper() for t in args.tickers ))

    data = yf.download(
                tickers=detail_tickers,
                period="2y",
                progress=False,
                group_by="ticker",
                threads=False,
            )
    
    for ticker in detail_tickers:
        raw_t = _extract_ticker_df(data, ticker, single_mode=(len(detail_tickers) == 1))
        res = evaluate_hb3r(ticker, raw_t, 4,  HB3RConfig()) #slice_history(ticker)
        print (res )
