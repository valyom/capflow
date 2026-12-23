import argparse
from dataclasses import dataclass
import pandas as pd
import yfinance as yf

from regime_cache import FileRegimeCacheBackend, RegimeCacheBackend, today_iso


@dataclass(frozen=True)
class HB3RConfig:
    min_price: float = 20.0
    max_price: float = 700# 120.0
    min_atr_pct: float = 4.0
    max_atr_pct: float = 7.5
    min_rel_vol: float = 1.3
    min_close_pos: float = 0.65
    max_range_25d_pct: float = 55.0
    min_ma50_slope_pct: float = 1.5
    stop_atr_mult: float = 1.5
    target_r: float = 3.0
    risk_usd: float = 30.0
    min_shares: int = 2
    min_regime: int = 4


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


def _extract_interest_coverage(yf_ticker: yf.Ticker, info: dict) -> float | None:
    """Смята EBIT / Interest Expense от последния годишен отчет (с резерва EBITDA / Interest)."""
    try:
        stmt = yf_ticker.income_stmt
        if stmt is not None and not stmt.empty:
            col = stmt.columns[0]
            interest = None
            for label in ("Interest Expense", "Interest Expense Non Operating"):
                if label in stmt.index and pd.notna(stmt.loc[label, col]):
                    interest = abs(float(stmt.loc[label, col]))
                    break

            ebit = None
            for label in ("EBIT", "Operating Income"):
                if label in stmt.index and pd.notna(stmt.loc[label, col]):
                    ebit = float(stmt.loc[label, col])
                    break

            if interest and interest > 0:
                if ebit is not None:
                    return ebit / interest
                ebitda = info.get("ebitda")
                if ebitda is not None:
                    return float(ebitda) / interest
    except Exception:
        return None
    return None


def get_fundamentals(ticker: str) -> dict:
    """Извлича P/E, EPS, задлъжнялост, лихвено покритие и ръст на приходите."""
    try:
        tk = yf.Ticker(ticker) 
        info = tk.info or {}
    except Exception:
        return {}

    industry = (info.get("industry") or "").strip()
    #print (f"{ticker} {industry}")
    is_reit = "REIT" in industry.upper()
    p_ffo = _estimate_p_ffo(tk, info) if is_reit else None

    price = info.get("currentPrice") or info.get("regularMarketPrice")
    trailing_eps = info.get("trailingEps")
    forward_eps = info.get("forwardEps")

    trailing_pe = info.get("trailingPE")
    if trailing_pe is None and price and trailing_eps and trailing_eps > 0:
        trailing_pe = price / trailing_eps

    forward_pe = info.get("forwardPE")
    if forward_pe is None and price and forward_eps and forward_eps > 0:
        forward_pe = price / forward_eps

    total_debt = info.get("totalDebt")
    total_cash = info.get("totalCash")
    ebitda = info.get("ebitda")

    net_debt_ebitda = None
    if total_debt is not None and total_cash is not None and ebitda and ebitda > 0:
        net_debt_ebitda = (total_debt - total_cash) / ebitda

    cash_to_debt = None
    if total_cash is not None and total_debt and total_debt > 0:
        cash_to_debt = total_cash / total_debt

    interest_cov = _extract_interest_coverage(tk, info)
    rev_growth = info.get("revenueGrowth")

    rev_growth_pct = round(rev_growth * 100.0, 1) if rev_growth is not None else None
    pe_for_peg = forward_pe if forward_pe is not None else trailing_pe
    peg = None
    if pe_for_peg is not None and pe_for_peg > 0 and rev_growth_pct is not None and rev_growth_pct > 0:
        peg = pe_for_peg / rev_growth_pct
    
    return {
        "trailing_pe": round(trailing_pe, 2) if trailing_pe is not None else None,
        "forward_pe": round(forward_pe, 2) if forward_pe is not None else None,
        "trailing_eps": trailing_eps,
        "forward_eps": forward_eps,
        "net_debt_ebitda": round(net_debt_ebitda, 2) if net_debt_ebitda is not None else None,
        "cash_to_debt": round(cash_to_debt, 2) if cash_to_debt is not None else None,
        "interest_cov": round(interest_cov, 1) if interest_cov is not None else None,
        "rev_growth_pct": round(rev_growth * 100.0, 1) if rev_growth is not None else None,
        "p_ffo": round(p_ffo, 2) if p_ffo is not None else None,
        "industry":industry,
        "is_reit":is_reit,
        "peg": round(peg, 2) if peg is not None else None,
    }


def resolve_regime(
    explicit_regime: int | None,
    target_date: str,
    backend: RegimeCacheBackend,
) -> tuple[int | None, str]:
    if explicit_regime is not None:
        return explicit_regime, f"CLI --regime={explicit_regime}"

    exact = backend.load(target_date)
    if exact is not None:
        return exact.score, f"кеш {exact.fetched_date}"

    latest = backend.load(None)
    if latest is not None:
        return latest.score, f"стар кеш от {latest.fetched_date}"

    return None, "липсва запис в ./data/cache/market_regime.json"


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

def _estimate_p_ffo(yf_ticker: yf.Ticker, info: dict) -> float | None:
    """Приблизително TTM P/FFO за REIT: Market Cap / сума от 4 тримесечия (Net Income + D&A)."""
    mcap = info.get("marketCap")
    if not mcap or mcap <= 0:
        return None

    ni_labels = ("Net Income From Continuing Operations", "Net Income")
    da_labels = (
        "Depreciation And Amortization",
        "Depreciation Amortization Depletion",
        "Depreciation",
    )

    def _sum_first_row(df: pd.DataFrame, labels: tuple[str, ...], cols: pd.Index) -> float | None:
        for label in labels:
            if label in df.index:
                series = pd.to_numeric(df.loc[label, cols], errors="coerce").dropna()
                if len(series) == len(cols):
                    return float(series.sum())
        return None

    try:
        qcf = yf_ticker.quarterly_cashflow
        if qcf is not None and not qcf.empty and len(qcf.columns) >= 4:
            cols = qcf.columns[:4]
            net_income = _sum_first_row(qcf, ni_labels, cols)
            da = _sum_first_row(qcf, da_labels, cols)
            if net_income is not None and da is not None:
                ffo = net_income + abs(da)
                if ffo > 0:
                    return float(mcap) / ffo

        cf = yf_ticker.cashflow
        if cf is not None and not cf.empty:
            cols = cf.columns[:1]
            net_income = _sum_first_row(cf, ni_labels, cols)
            da = _sum_first_row(cf, da_labels, cols)
            if net_income is not None and da is not None:
                ffo = net_income + abs(da)
                if ffo > 0:
                    return float(mcap) / ffo
    except Exception:
        return None
    return None

def evaluate_hb3r(
    ticker: str,
    df: pd.DataFrame,
    regime_score: int | None,
    cfg: HB3RConfig = HB3RConfig(),
) -> dict:
    clean = df.dropna(subset=["Open", "High", "Low", "Close", "Volume"])
    price = round(float(clean["Close"].iloc[-1]), 2) if not clean.empty else None

    if regime_score is None:
        return {
            "ticker": ticker,
            "signal": False,
            "price": price,
            "reason": "Няма кеширан режим (пусни market_regime.py или подай --regime)",
        }

    if len(clean) < 200:
        return {
            "ticker": ticker,
            "signal": False,
            "price": price,
            "reason": "Недостатъчна история (<200 бара за SMA200)",
        }

    last = clean.iloc[-1]
    price_f = float(last["Close"])
    high = float(last["High"])
    low = float(last["Low"])
    vol = float(last["Volume"])

    atr14 = float(compute_atr14(clean).iloc[-1])
    atr_pct = (atr14 / price_f) * 100.0

    avg_vol20 = float(clean["Volume"].iloc[-21:-1].mean())
    rel_vol = vol / avg_vol20 if avg_vol20 > 0 else 0.0

    bar_span = high - low
    close_pos = (price_f - low) / bar_span if bar_span > 0 else 0.0

    high_25 = float(clean["High"].iloc[-25:].max())
    low_25 = float(clean["Low"].iloc[-25:].min())
    range_25d_pct = ((high_25 - low_25) / low_25) * 100.0 if low_25 > 0 else 999.0

    sma20 = float(clean["Close"].rolling(20).mean().iloc[-1])
    sma50_series = clean["Close"].rolling(50).mean()
    sma50 = float(sma50_series.iloc[-1])
    sma50_20d_ago = float(sma50_series.iloc[-21])
    sma50_slope_pct = ((sma50 / sma50_20d_ago) - 1.0) * 100.0 if sma50_20d_ago > 0 else -999.0
    sma200 = float(clean["Close"].rolling(200).mean().iloc[-1])

    base = {
        "ticker": ticker,
        "price": round(price_f, 2),
        "atr_pct": round(atr_pct, 1),
        "rel_vol": round(rel_vol, 2),
        "close_pos_pct": round(close_pos * 100.0),
    }

    checks = [
        (regime_score >= cfg.min_regime, f"Режимът е {regime_score}/5 (hb3r иска >= {cfg.min_regime}/5)"),
        (cfg.min_price <= price_f <= cfg.max_price, f"Цена {price_f:.2f}$ извън {cfg.min_price:.0f}–{cfg.max_price:.0f}$"),
        (cfg.min_atr_pct <= atr_pct <= cfg.max_atr_pct, f"ATR% {atr_pct:.1f}% извън {cfg.min_atr_pct:.1f}%–{cfg.max_atr_pct:.1f}%"),
        (rel_vol >= cfg.min_rel_vol, f"Обем {rel_vol:.2f}x < {cfg.min_rel_vol:.1f}x"),
        (close_pos >= cfg.min_close_pos, f"Затваряне в бара {close_pos * 100:.0f}% < {cfg.min_close_pos * 100:.0f}%"),
        (range_25d_pct <= cfg.max_range_25d_pct, f"25д диапазон {range_25d_pct:.1f}% > {cfg.max_range_25d_pct:.1f}%"),
        (price_f > sma20 and price_f > sma50 and price_f > sma200, f"Под средните (SMA20={sma20:.2f}, SMA50={sma50:.2f}, SMA200={sma200:.2f})"),
        (sma50 > sma200 and sma50_slope_pct >= cfg.min_ma50_slope_pct, f"Наклон SMA50 {sma50_slope_pct:+.1f}% (< +{cfg.min_ma50_slope_pct:.1f}%) или SMA50 <= SMA200"),
    ]

    for passed, fail_msg in checks:
        if not passed:
            return {**base, "signal": False, "reason": fail_msg}

    entry = round(high + 0.05, 2)
    stop_dist = cfg.stop_atr_mult * atr14
    sl = round(entry - stop_dist, 2)
    risk_per_share = entry - sl
    qty = int(cfg.risk_usd // risk_per_share) if risk_per_share > 0 else 0

    if qty < cfg.min_shares:
        return {
            **base,
            "signal": False,
            "reason": f"Обем {qty} акц. < минимум {cfg.min_shares} при 1R={cfg.risk_usd:.0f}$",
        }

    tp = round(entry + cfg.target_r * risk_per_share, 2)
    return {
        **base,
        "signal": True,
        "entry": entry,
        "sl": sl,
        "tp": tp,
        "qty": qty,
        "risk_usd": round(qty * risk_per_share, 2),
        "reason": "",
        "note": f"hb3r | G{regime_score}/5 | 1R={cfg.risk_usd:.0f}$ | ATR {atr_pct:.1f}% обем {rel_vol:.1f}x, time stop 8-10д",
    }

def _fmt_num(val: float | int | None, suffix: str = "", digits: int = 2, signed: bool = False) -> str:
    if val is None:
        return "-"
    spec = f"+.{digits}f" if signed else f".{digits}f"
    return f"{val:{spec}}{suffix}"

def print_legend() -> None:
    print("\n=== ЛЕГЕНДА НА ФУНДАМЕНТАЛНИТЕ ПОКАЗАТЕЛИ (ОРИЕНТИР ЗА ИНДУСТРИЯ / TECH) ===")
    sep = "-" * 116
    print(sep)
    print(
        f"{'КОЛОНА':<6} | {'ПОКАЗАТЕЛ':<22} | {'СИЛНО / СПОКОЙНО':<26} | "
        f"{'УМЕРЕНО / ПРОВЕРИ':<26} | {'РИСК / ВНИМАНИЕ'}"
    )
    print(sep)
    rows = [
        (
            "P/E",
            "Цена / Печалба (TTM)",
            "< 20 (или < сектор)",
            "20 – 35 (при растеж)",
            "> 40 или '-' (загуба / срив в EPS)",
        ),
        (
            "P/Ee",
            "Forward P/E (с 'e')",
            "< 20e (разумен растеж)",
            "20e – 35e (бърз софтуер)",
            "> 45e (скъпи очаквания)",
        ),
        (
            "P/E*",
            "TTM P/FFO REIT (с 'F')",
            "< 15F (добра оценка)",
            "15F–25F (30–48F растеж)",
            "> 50F (много скъп REIT)",
        ),
        (
            "ND/EB",
            "Нетен дълг / EBITDA",
            "< 0x (кеш > дълг) .. 2x",
            "2.0x – 3.5x",
            "> 4.0x (тежък дълг при високи лихви)",
        ),
        (
            "C/D",
            "Кеш / Общ дълг",
            ">= 0.50x (силен буфер)",
            "0.20x – 0.49x",
            "< 0.15x (малко кеш спрямо дълга)",
        ),
        (
            "INT",
            "Лихвено покритие",
            ">= 6.0x (лесно плаща)",
            "3.0x – 5.9x",
            "< 2.5x (лихвите изяждат печалбата)",
        ),
        (
            "REV%",
            "Ръст приходи (YoY)",
            ">= +15.0% (мотор за 3R)",
            "+5.0% .. +14.9%",
            "< 0.0% (свиващ се бизнес)",
        ),
        (
            "PEG",
            "P/E към ръст приходи",
            "<= 1.20 (силен растеж)",
            "1.21 – 2.00 (балансирано)",
            "> 2.00 (скъпо за темпа)",
        ),
        ]
    for col, name, good, mid, bad in rows:
        print(f"{col:<6} | {name:<22} | {good:<26} | {mid:<26} | {bad}")
        print(sep)

    print(
        "Забележка: 'F' = ориентировъчно TTM P/FFO при REIT (Market Cap / 4 трим. (Net Income + D&A)); "
        "'e' = Forward P/E при липсващо TTM P/E или TTM P/E > 100; '-' = липсват данни в Yahoo."
    )

def _short_industry(name: str, width: int = 16) -> str:
    if not name or name == "-":
        return "-"
    replacements = {
        "REIT - ": "REIT:",
        "Facilities": "Fac.",
        "Instruments & Supplies": "Instr.",
        "Infrastructure": "Infra",
        "Advertising Agencies": "Ad Agencies",
        "Biotechnology": "Biotech",
    }
    for old, new in replacements.items():
        name = name.replace(old, new)
    return name[:width]


def print_table(
        results: list[dict],
        regime_score: int | None,
        regime_src: str,
        show_all: bool,
        ) -> None:
    rows = results if show_all else [r for r in results if r["signal"]]
    regime_label = f"{regime_score}/5" if regime_score is not None else "N/A"
    print(f"\n=== SWING СКРИЙНИНГ (HB3R | РЕЖИМ: {regime_label} [{regime_src}]) ===")
    if not rows:
        print("Няма кандидати със сигнал ДА (добави --all, за да видиш причините за всички тикери).")
        return
    header = (
        f"{'ТИКЕР':<6} | {'ИНДУСТРИЯ':<16} | {'СИГНАЛ':<6} | {'ЦЕНА':>7} | {'ATR%':>5} | {'ОБЕМ':>5} | "
        f"{'БАР':>4} | {'ВХОД':>7} | {'SL':>7} | {'TP(3R)':>7} | {'БР':>3} | "
        f"{'P/E':>6} | {'ND/EB':>6} | {'C/D':>5} | {'INT':>5} | {'REV%':>6} | {'PEG':>5} | ПРИЧИНА"
    )
    sep = "-" * max(len(header) + 14 , 152)
    print(sep)
    print(header)
    print(sep)
    for r in rows:
        fund = r.get("fundamentals") or {}
        sig = "ДА" if r["signal"] else "НЕ"
        bar_txt = f"{r['close_pos_pct']}%" if r.get("close_pos_pct") is not None else "-"
        qty_txt = str(r["qty"]) if r.get("qty") is not None else "-"
        ind_txt = _short_industry(fund.get("industry") or "-")
        nd_txt = _fmt_num(fund.get("net_debt_ebitda"), "x")
        cd_txt = _fmt_num(fund.get("cash_to_debt"), "x")
        int_txt = _fmt_num(fund.get("interest_cov"), "x", 1)
        rev_txt = _fmt_num(fund.get("rev_growth_pct"), "%", 1, signed=True)
        peg_txt = _fmt_num(fund.get("peg"))
        
        t_pe = fund.get("trailing_pe")
        f_pe = fund.get("forward_pe")
        if fund.get("is_reit") and fund.get("p_ffo") is not None:
            pe_txt = _fmt_num(fund.get("p_ffo"), "F")
        elif (t_pe is None or t_pe > 100) and f_pe is not None:
            pe_txt = _fmt_num(f_pe, "e")
        else:
            pe_txt = _fmt_num(t_pe)

        print(
            f"{r['ticker']:<6} | {ind_txt:<16} | {sig:<6} | {_fmt_num(r.get('price')):>7} | "
            f"{_fmt_num(r.get('atr_pct'), '%', 1):>5} | {_fmt_num(r.get('rel_vol'), 'x', 2):>5} | "
            f"{bar_txt:>4} | {_fmt_num(r.get('entry')):>7} | {_fmt_num(r.get('sl')):>7} | "
            f"{_fmt_num(r.get('tp')):>7} | {qty_txt:>3} | "
            f"{pe_txt:>6} | {nd_txt:>6} | {cd_txt:>5} | {int_txt:>5} | {rev_txt:>6} | {peg_txt:>5} | "
            f"{r.get('reason', '')}"
        )
        print(sep)

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="HB3R High-Beta Swing Scanner")
    parser.add_argument(
    "--tickers",
        nargs="+",
        default=[],
        metavar="TICKER",
        help="Списък от тикери за оценка в режим hb3r",
    )
    parser.add_argument(
        "--regime",
        type=int,
        default=None,
        help="Ръчно презаписване на пазарния режим 0..5 (иначе чете RegimeCacheBackend)",
    )
    parser.add_argument(
        "--all",
        action="store_true",
        help="Показва всички тикери заедно с причините и фундаменталните показатели",
    )
    parser.add_argument(
        "--legend",
        action="store_true",
        help="Отпечатва легенда за тълкуване на фундаменталните показатели",
    )
    parser.add_argument(
        "--as-of",
        type=str,
        default=None,
        help="Историческа дата YYYY-MM-DD (по избор)",
    )
    parser.add_argument(
        "--bars-back",
        type=int,
        default=0,
        help="Връщане N бара назад (по избор)",
    )
    args = parser.parse_args()
    if not args.tickers and not args.legend:
        parser.error("Подай --tickers ... или --legend.")
    
    if args.tickers:
        detail_tickers = list(dict.fromkeys(t.upper() for t in args.tickers))
        cache_backend = FileRegimeCacheBackend()
        target_date = args.as_of or today_iso()
        regime_score, regime_src = resolve_regime(args.regime, target_date, cache_backend)
        data = yf.download(
            tickers=detail_tickers,
            period="2y",
            progress=False,
            group_by="ticker",
            threads=False,
        )
        cfg = HB3RConfig()
        results: list[dict] = []
        for ticker in detail_tickers:
            raw_t = _extract_ticker_df(data, ticker, single_mode=(len(detail_tickers) == 1))
            hist_t = slice_history(raw_t, as_of=args.as_of, bars_back=args.bars_back)
            res = evaluate_hb3r(ticker, hist_t, regime_score=regime_score, cfg=cfg)
            if res["signal"] or args.all:
                res["fundamentals"] = get_fundamentals(ticker)
            results.append(res)
        print_table(results, regime_score=regime_score, regime_src=regime_src, show_all=args.all)
    if args.legend:
        print_legend()