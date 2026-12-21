 
import sys
import argparse
import json
from pathlib import Path
from zoneinfo import ZoneInfo 
from i18n import configure_from_argv, tr
from help_prints import GREEN, YELLOW, RED, CYAN, BOLD, RESET, pad_ansi
from datetime import datetime
from indicators import (
    add_ma_argument,
    compute_close_indicators,
    compute_futures_change,
    ma_labels,
)
from prices import fetch_close_history, fetch_futures_daily_bars, fetch_latest_close

TICKER_WIDTH = 6
DESCRIPTION_WIDTH = 34
PRICE_WIDTH = 9
PERCENT_WIDTH = 9
TABLE_WIDTH = TICKER_WIDTH + DESCRIPTION_WIDTH + PRICE_WIDTH + 4 * PERCENT_WIDTH + 6


def print_market_table_header(description_label, today_label, ma_mode, today_width=PERCENT_WIDTH):
    ma20_label, ma50_label, ma200_label = ma_labels(ma_mode)
    columns = [
        (tr("ТИКЕР", "TICKER"), TICKER_WIDTH, "<"),
        (description_label, DESCRIPTION_WIDTH, "<"),
        (tr("ЦЕНА", "PRICE"), PRICE_WIDTH, ">"),
        (today_label, today_width, ">"),
        (f"vs {ma20_label}", PERCENT_WIDTH, ">"),
        (f"vs {ma50_label}", PERCENT_WIDTH, ">"),
        (f"vs {ma200_label}", PERCENT_WIDTH, ">"),
    ]
    header = " ".join(pad_ansi(label, width, align) for label, width, align in columns)
    print(BOLD + header + RESET)
    print("-" * (TABLE_WIDTH + today_width - PERCENT_WIDTH))


def format_market_table_row(ticker, description, price, changes, today_width=PERCENT_WIDTH):
    fields = [
        pad_ansi(ticker, TICKER_WIDTH),
        pad_ansi(description, DESCRIPTION_WIDTH),
        f"{price:>{PRICE_WIDTH}.2f}" if price is not None else f"{'N/A':>{PRICE_WIDTH}}",
        pad_ansi(changes[0], today_width, ">"),
        *(pad_ansi(change, PERCENT_WIDTH, ">") for change in changes[1:]),
    ]
    return " ".join(fields)

# Речник: (Име за показване, Yahoo тикер, Описание, Инверсна логика при риск)
INDICATORS = [
    ("SPY",   "SPY",      "S&P 500 (Гиганти)",       False),
    ("RSP",   "RSP",      "S&P 500 (Равно тегло)",   False),
    ("QQQ",   "QQQ",      "Nasdaq-100 (Технологии)", False),
    ("IWM",   "IWM",      "Russell 2000 (Малки)",    False),
    ("MDY",   "MDY",      "S&P 400 (Средни)",        False),
    ("DIA",   "DIA",      "Dow Jones 30",            False),
    ("HYG",   "HYG",      "Високодоходни облигации", False),
    ("US10Y", "^TNX",     "10г. лихва САЩ (%)",      True),
    ("UUP",   "UUP",      "Щатски долар (Индекс)",   True),
    ("WTI",   "CL=F",     "Петрол WTI ($/барел)",    True),
    ("GOLD",  "GC=F",     "Злато ($/унция)",         False),
    ("VIX",   "^VIX",     "Индекс на страха",        True),
]

SECTORS = [
    ("XLV",  "Здравеопазване (-> XDWH)"),
    ("XLP",  "Основни стоки (-> XDWS)"),
    ("XLU",  "Комунални услуги (Def.)"),
    ("XLRE", "Недвижими имоти (REIT)"),
    ("XLK",  "Технологии (-> SMH)"),
    ("XLC",  "Комуникации / Big Tech"),
    ("XLY",  "Циклични стоки (Risk-On)"),
    ("XLF",  "Финанси и Банки"),
    ("XLI",  "Индустрия"),
    ("XLE",  "Енергия / Петрол"),
    ("XLB",  "Материали и Метали"),
]

FUTURES = [
    ("ES=F",  "S&P 500 Futures (E-Mini)"),
    ("NQ=F",  "Nasdaq-100 Futures (Tech)"),
    ("RTY=F", "Russell 2000 Futures (Small)"),
    ("YM=F",  "Dow Jones Futures (Ind.)"),
]


def fmt_pct(val, inverse=False):
    # При инверсни индикатори (VIX, лихви, скъп долар, петрол) падането е зелено, а ръстът е червен
    if not inverse:
        c = GREEN if val > 0.005 else (RED if val < -0.005 else YELLOW)
    else:
        c = GREEN if val < -0.005 else (RED if val > 0.005 else YELLOW)
    return f"{c}{val:+6.2%}{RESET}"


def run_macro_dashboard(ma_mode="ema"):
    tickers = [item[1] for item in INDICATORS]
    raw = fetch_close_history(tickers, period="1y", interval="1d", auto_adjust=True, ffill=False)
    print(f"\n{BOLD}=== {tr('ПЪЛЕН ПАЗАРЕН РАДАР (1 РЕД НА ИНДИКАТОР)', 'FULL MARKET RADAR (1 ROW PER INDICATOR)')} ==={RESET}")
    print_market_table_header(tr("ОПИСАНИЕ", "DESCRIPTION"), tr("ДНЕС", "TODAY"), ma_mode)

    for label, symbol, desc, inverse in INDICATORS:
        if symbol not in raw or raw[symbol].dropna().empty:
            print(format_market_table_row(label, desc, None, ["N/A"] * 4))
            continue

        s = raw[symbol].dropna()
        curr = float(s.iloc[-1])
        prev = float(s.iloc[-2]) if len(s) >= 2 else curr
        chg = (curr / prev) - 1

        ind = compute_close_indicators(s, ma_mode=ma_mode)
        if ind is None:
            print(format_market_table_row(label, desc, None, ["N/A"] * 4))
            continue

        changes = [fmt_pct(value, inverse) for value in (chg, ind.dist20, ind.dist50, ind.dist200)]
        print(format_market_table_row(f"{BOLD}{label}{RESET}", desc, curr, changes))


DEFAULT_SECTOR_COMPARISONS = Path("cfg") / "sector_comparisons.json"


def load_sector_comparisons(config_path):
    with open(config_path, encoding="utf-8") as config_file:
        config = json.load(config_file)
    comparisons = config.get("comparisons")
    if not isinstance(comparisons, list):
        raise ValueError("Sector comparison config must contain a 'comparisons' list")
    available = {symbol for symbol, _ in SECTORS}
    for comparison in comparisons:
        for side in ("left", "right"):
            group = comparison.get(side)
            if not isinstance(group, list) or not group or not all(isinstance(s, str) for s in group):
                raise ValueError(f"Each comparison needs a non-empty '{side}' ticker list")
            unknown = set(group) - available
            if unknown:
                raise ValueError(f"Unknown sector ticker(s) in {side}: {', '.join(sorted(unknown))}")
        if not comparison.get("name_bg") or not comparison.get("name_en"):
            raise ValueError("Each comparison needs name_bg and name_en")
    return comparisons

def compute_sector_scores(s, ind, chg: float, spy_chg: float, spy_ret20: float) -> tuple[int, int]:
    """
    Изчислява две независими 10-точкови оценки за сектор:
    1) SWING SCORE (0-10): пресен моментум, бича подредба, RS спрямо SPY и свиване на волатилността.
    2) UCITS SCORE (0-10): убедителен бичи тренд (> SMA200), отстъпка под SMA20, подкрепа при SMA50 и зелен ден.
    """
    # --- 1. SWING SCORE (Макс 10 т.) ---
    swing = 0
    if 0.0 < ind.dist20 < 0.045:
        swing += 2
    if ind.dist50 > 0.0 and ind.ma20 > ind.ma50:
        swing += 2
    if ind.dist200 > 0.0:
        swing += 2

    sec_ret20 = (float(s.iloc[-1]) / float(s.iloc[-21]) - 1.0) if len(s) >= 21 else 0.0
    if sec_ret20 > spy_ret20:
        swing += 1
    if chg > 0.0:
        swing += 1

    # Свиване на волатилността (5-дневен диапазон спрямо 14-дневен)
    daily_range = s.diff().abs().dropna()
    # Ако последният бар е от днес (текуща отворена сесия), го изключваме от ATR сметката
    last_bar_date = daily_range.index[-1].date() if not daily_range.empty else None
    ny_today = datetime.now(ZoneInfo("America/New_York")).date()
    closed_ranges = daily_range.iloc[:-1] if last_bar_date == ny_today else daily_range

    if len(closed_ranges) >= 14:
        atr5 = float(closed_ranges.iloc[-5:].mean())
        atr14 = float(closed_ranges.iloc[-14:].mean())
        if atr14 > 0 and (atr5 / atr14) < 0.95:
            swing += 2

    # --- 2. UCITS SCORE (Макс 10 т.) ---
    if ind.dist200 <= 0.0:
        ucits = 0
    else:
        # 2 т. за убедителен бичи тренд (> +1.5% над SMA200), 1 т. ако е на ръба (0% .. +1.5%)
        ucits = 2 if ind.dist200 > 0.015 else 1
        if len(s) >= 220:
            sma200_prev = float(s.iloc[:-20].rolling(200).mean().iloc[-1])
            if ind.ma200 > sma200_prev:
                ucits += 1

        # Отстъпка от краткосрочния връх (vs SMA20)
        if -0.035 <= ind.dist20 <= -0.005:
            ucits += 3
        elif -0.055 <= ind.dist20 < -0.035:
            ucits += 2
        elif 0.0 < ind.dist20 <= 0.020:
            ucits += 1

        # Позиция спрямо институционалната подкрепа (SMA50)
        if 0.0 <= ind.dist50 <= 0.020:
            ucits += 2
        elif -0.015 <= ind.dist50 < 0.0:
            ucits += 1

        # Потвърждение за спиране на спада: строго зелен ден (chg > 0)
        if chg > 0.0:
            ucits += 1

        delta = s.diff()
        gain = delta.clip(lower=0).rolling(14).mean()
        loss = (-delta.clip(upper=0)).rolling(14).mean()
        rs = gain / loss.replace(0, float("nan"))
        rsi14 = float((100 - (100 / (1 + rs))).iloc[-1]) if not rs.empty else 50.0
        if 38.0 <= rsi14 <= 52.0:
            ucits += 1

    return min(swing, 10), min(ucits, 10)


def fmt_score(score: int) -> str:
    col = GREEN if score >= 7 else (YELLOW if score >= 5 else RED)
    return f"{col}{score:>2}/10{RESET}"

def run_sectors_section(ma_mode="ema", comparison_config=DEFAULT_SECTOR_COMPARISONS):
    comparisons = load_sector_comparisons(comparison_config)
    symbols = [item[0] for item in SECTORS] + ["SPY"]
    raw = fetch_close_history(symbols, period="1y", interval="1d", auto_adjust=True, ffill=False)
    print(f"\n{BOLD}=== {tr('СЕКТОРНА РОТАЦИЯ (11 SECTORS -> XDWH / XDWS)', 'SECTOR ROTATION (11 SECTORS -> XDWH / XDWS)')} ==={RESET}")
    ma20_label, ma50_label, ma200_label = ma_labels(ma_mode)

    score_width = 7
    sec_table_width = TABLE_WIDTH + 2 * (score_width + 1)
    sec_columns = [
        (tr("ТИКЕР", "TICKER"), TICKER_WIDTH, "<"),
        (tr("СЕКТОР / РОЛЯ", "SECTOR / ROLE"), DESCRIPTION_WIDTH, "<"),
        (tr("ЦЕНА", "PRICE"), PRICE_WIDTH, ">"),
        (tr("ДНЕС", "TODAY"), PERCENT_WIDTH, ">"),
        (f"vs {ma20_label}", PERCENT_WIDTH, ">"),
        (f"vs {ma50_label}", PERCENT_WIDTH, ">"),
        (f"vs {ma200_label}", PERCENT_WIDTH, ">"),
        ("SWING", score_width, ">"),
        ("UCITS", score_width, ">"),
    ]
    print(BOLD + " ".join(pad_ansi(lbl, w, al) for lbl, w, al in sec_columns) + RESET)
    print("-" * sec_table_width)

    spy_chg = 0.0
    spy_ret20 = 0.0
    if "SPY" in raw and not raw["SPY"].dropna().empty:
        spy_s = raw["SPY"].dropna()
        spy_chg = (float(spy_s.iloc[-1]) / float(spy_s.iloc[-2]) - 1.0) if len(spy_s) >= 2 else 0.0
        spy_ret20 = (float(spy_s.iloc[-1]) / float(spy_s.iloc[-21]) - 1.0) if len(spy_s) >= 21 else 0.0

    metrics: dict[str, tuple[float, float]] = {}

    for symbol, desc in SECTORS:
        if symbol not in raw or raw[symbol].dropna().empty:
            print(format_market_table_row(symbol, desc, None, ["N/A"] * 4) + f" {'N/A':>{score_width}} {'N/A':>{score_width}}")
            continue

        s = raw[symbol].dropna()
        curr = float(s.iloc[-1])
        prev = float(s.iloc[-2]) if len(s) >= 2 else curr
        chg = (curr / prev) - 1

        ind = compute_close_indicators(s, ma_mode=ma_mode)
        if ind is None:
            print(format_market_table_row(symbol, desc, None, ["N/A"] * 4) + f" {'N/A':>{score_width}} {'N/A':>{score_width}}")
            continue

        metrics[symbol] = (chg, ind.dist20)
        highlight = CYAN if symbol in ("XLV", "XLP", "XLK") else BOLD
        sw_score, ucits_score = compute_sector_scores(s, ind, chg, spy_chg, spy_ret20)

        changes = [fmt_pct(value) for value in (chg, ind.dist20, ind.dist50, ind.dist200)]
        base_row = format_market_table_row(f"{highlight}{symbol}{RESET}", desc, curr, changes)
        print(f"{base_row} {pad_ansi(fmt_score(sw_score), score_width, '>')} {pad_ansi(fmt_score(ucits_score), score_width, '>')}")

    # Групите са с равно тегло; спредът е доходността на лявата група минус дясната.
    if comparisons:
        status_width = 25
        today_width = 9
        ma_width = max(PERCENT_WIDTH, len(f"vs {ma20_label}"))
        signatures = [
            f"{'+'.join(item['left'])} vs {'+'.join(item['right'])}"
            for item in comparisons
        ]
        signature_width = max(len(tr("СИГНАТУРА", "SIGNATURE")), *(len(s) for s in signatures))
        name_width = max(DESCRIPTION_WIDTH, *(len(tr(item["name_bg"], item["name_en"])) for item in comparisons))
        comparison_width = status_width + today_width + ma_width + signature_width + name_width + 4
        print(f"\n{BOLD}=== {tr('СЕКТОРНИ СРАВНЕНИЯ', 'SECTOR COMPARISONS')} ==={RESET}")
        headings = [
            pad_ansi(tr("СИГНАТУРА", "SIGNATURE"), signature_width),
            pad_ansi(tr("СТАТУС", "STATUS"), status_width),
            pad_ansi(tr("ДНЕС", "TODAY"), today_width, ">"),
            pad_ansi(f"vs {ma20_label}", ma_width, ">"),
            pad_ansi(tr("СРАВНЕНИЕ", "COMPARISON"), name_width),
        ]
        print(BOLD + " ".join(headings) + RESET)
        print("-" * comparison_width)
        for comparison, signature in zip(comparisons, signatures):
            left, right = comparison["left"], comparison["right"]
            needed = set(left + right)
            name = tr(comparison["name_bg"], comparison["name_en"])
            if not needed.issubset(metrics):
                missing = ", ".join(sorted(needed - metrics.keys()))
                status = f"{YELLOW}{tr('НЯМА ДАННИ', 'MISSING DATA')}{RESET}"
                print(" ".join((pad_ansi(signature, signature_width),
                                 pad_ansi(status, status_width),
                                 pad_ansi("N/A", today_width, ">"),
                                 pad_ansi("N/A", ma_width, ">"),
                                 f"{name} ({missing})")))
                continue
            left_day = sum(metrics[s][0] for s in left) / len(left)
            right_day = sum(metrics[s][0] for s in right) / len(right)
            left_ma20 = sum(metrics[s][1] for s in left) / len(left)
            right_ma20 = sum(metrics[s][1] for s in right) / len(right)
            spread_day, spread_ma20 = left_day - right_day, left_ma20 - right_ma20
            if spread_ma20 > 0.01:
                status = tr(f"води {', '.join(left)}", f"{', '.join(left)} leads")
                status_color = GREEN
            elif spread_ma20 < -0.01:
                status = tr(f"води {', '.join(right)}", f"{', '.join(right)} leads")
                status_color = YELLOW
            else:
                status = tr("баланс", "balanced")
                status_color = CYAN
            status = f"{status_color}{status}{RESET}"
            print(" ".join((pad_ansi(signature, signature_width),
                             pad_ansi(status, status_width),
                             pad_ansi(fmt_pct(spread_day), today_width, ">"),
                             pad_ansi(fmt_pct(spread_ma20), ma_width, ">"),
                             name)))


def run_futures_section(ma_mode="ema"):
    symbols = [item[0] for item in FUTURES]
    daily_bars = fetch_futures_daily_bars(symbols, period="1y")
    live_map = fetch_latest_close(symbols, period="5d", interval="15m")

    print(f"\n{BOLD}=== {tr('ФЮЧЪРСИ (24/5 ЖИВ ПУЛС ПРЕДИ ОТВАРЯНЕ НА БОРСИТЕ)', 'FUTURES (24/5 LIVE PULSE BEFORE MARKET OPEN)')} ==={RESET}")
    today_label = tr("НОЩ/ДНЕС", "OVERNIGHT/TODAY")
    today_width = max(PERCENT_WIDTH, len(today_label))
    print_market_table_header(tr("ОПИСАНИЕ", "DESCRIPTION"), today_label, ma_mode, today_width)

    for symbol, desc in FUTURES:
        df = daily_bars.get(symbol)
        if df is None or df.empty:
            print(format_market_table_row(symbol, desc, None, ["N/A"] * 4, today_width))
            continue

        d_series = df["Close"]
        live_price = live_map.get(symbol, float(d_series.iloc[-1]))
        chg, is_roll = compute_futures_change(df, live_price)

        ind = compute_close_indicators(d_series, ma_mode=ma_mode)
        if ind is None:
            print(format_market_table_row(symbol, desc, None, ["N/A"] * 4, today_width))
            continue

        d20 = (live_price / ind.ma20) - 1
        d50 = (live_price / ind.ma50) - 1
        d200 = (live_price / ind.ma200) - 1

        changes = [fmt_pct(value) for value in (chg, d20, d50, d200)]
        row_text = format_market_table_row(f"{BOLD}{symbol}{RESET}", desc, live_price, changes, today_width)
        if is_roll:
            row_text += f" {YELLOW}[ROLL]{RESET}"
        print(row_text)

def us_smh_price_to_eur():
    live_fx = fetch_latest_close(["SMH", "EURUSD=X"], period="5d", interval="15m")
    if "SMH" not in live_fx or "EURUSD=X" not in live_fx:
        return
    smh_us = live_fx["SMH"]
    eurusd = live_fx["EURUSD=X"]

    fair_smh_mi = (smh_us * 0.1859) / eurusd
    print("-" * 82)
    print(f"SMH US: {smh_us:.2f} $ | EUR/USD: {eurusd:.4f} -> {tr('Справедлива цена', 'Fair value')} SMH.MI: {fair_smh_mi:.2f} EUR")

def print_macro_legend(ma_mode="ema"):
    ma20_label, _, _ = ma_labels(ma_mode)
    print(f"\n{BOLD}=== {tr('ЛЕГЕНДА ЗА ЦВЕТОВЕТЕ И ПРАГОВЕТЕ В MACRO', 'MACRO COLOR & THRESHOLD LEGEND')} ==={RESET}")
    print("-" * 82)
    print(f"{BOLD}1. {tr('Процентни колони (ДНЕС, vs MA20/50/200 и Спредове)', 'Percentage columns (TODAY, vs MA20/50/200 and Spreads)')}:{RESET}")
    print(f"   {GREEN}> +0.50%{RESET}          : {tr('Силен положителен импулс / преднина на лявата група', 'Strong positive momentum / left group advantage')}")
    print(f"   {YELLOW}-0.50% .. +0.50%{RESET}  : {tr('Неутрална зона / странично движение без ясен импулс', 'Neutral zone / sideways movement without clear momentum')}")
    print(f"   {RED}< -0.50%{RESET}          : {tr('Ясен спад / преднина на дясната група при сравнения', 'Clear decline / right group advantage in comparisons')}")

    print(f"\n{BOLD}2. {tr('Инверсни индикатори (VIX, US10Y, UUP, WTI)', 'Inverse indicators (VIX, US10Y, UUP, WTI)')}:{RESET}")
    print(f"   {GREEN}< -0.50%{RESET}          : {tr('Благоприятно за акциите (падащи лихви, VIX, долар или петрол)', 'Favorable for equities (falling yields, VIX, dollar or oil)')}")
    print(f"   {YELLOW}-0.50% .. +0.50%{RESET}  : {tr('Неутрален натиск върху пазара', 'Neutral market pressure')}")
    print(f"   {RED}> +0.50%{RESET}          : {tr('Неблагоприятно / затягане (растящи лихви, VIX, долар или петрол)', 'Unfavorable / tightening (rising yields, VIX, dollar or oil)')}")
           
    print(f"\n{BOLD}3. {tr(f'Статус в СЕКТОРНИ СРАВНЕНИЯ (базиран на спреда vs {ma20_label})', f'Status in SECTOR COMPARISONS (based on spread vs {ma20_label})')}:{RESET}")
    print(f"   {GREEN}{tr('води <лява група>', 'leads <left>')}{RESET}   : {tr(f'Спред vs {ma20_label} > +1.00% (отчетливо предимство на лявата група)', f'Spread vs {ma20_label} > +1.00% (clear left group lead)')}")
    print(f"   {CYAN}{tr('баланс', 'balanced')}{RESET}            : {tr(f'Спред vs {ma20_label} между -1.00% и +1.00% (равновесие)', f'Spread vs {ma20_label} between -1.00% and +1.00% (equilibrium)')}")
    print(f"   {YELLOW}{tr('води <дясна група>', 'leads <right>')}{RESET}  : {tr(f'Спред vs {ma20_label} < -1.00% (отчетливо предимство на дясната група)', f'Spread vs {ma20_label} < -1.00% (clear right group lead)')}")

    print(f"\n{BOLD}4. {tr('Акценти в СЕКТОРНА РОТАЦИЯ', 'Highlights in SECTOR ROTATION')}:{RESET}")
    print(f"   {CYAN}XLV / XLP / XLK{RESET}   : {tr('Ключови референтни сектори за портфейла (XDWH / XDWS / SMH)', 'Key reference sectors for the portfolio (XDWH / XDWS / SMH)')}")

    print(f"\n{BOLD}5. {tr('Точкови оценки в СЕКТОРНА РОТАЦИЯ (0–10 т.)', 'Scoring System in SECTOR ROTATION (0–10 pts)')}:{RESET}")
    print(f"   {BOLD}SWING (0–10){RESET} : {tr('Оценява краткосрочен пробивен моментум:', 'Evaluates short-term breakout momentum:')}")
    print(f"                  • +2 {tr('т.', 'pts')}: {tr('0% < vs MA20 < +4.5% (свеж тренд, не е прегрял)', '0% < vs MA20 < +4.5% (fresh trend, not overextended)')}")
    print(f"                  • +2 {tr('т.', 'pts')}: {tr('Цена > MA50 и MA20 > MA50 (бича подредба)', 'Price > MA50 and MA20 > MA50 (bullish alignment)')}")
    print(f"                  • +2 {tr('т.', 'pts')}: {tr('Цена > MA200 (дългосрочен възходящ тренд)', 'Price > MA200 (long-term uptrend)')}")
    print(f"                  • +2 {tr('т.', 'pts')}: {tr('Свиване на волатилността (ATR5 / ATR14 < 0.95)', 'Volatility contraction (ATR5 / ATR14 < 0.95)')}")
    print(f"                  • +1 {tr('т.', 'pt')}:  {tr('20-дневна доходност > SPY (относителна сила)', '20-day return > SPY (relative strength)')}")
    print(f"                  • +1 {tr('т.', 'pt')}:  {tr('Положителен дневен бар (ДНЕС > 0%)', 'Positive daily bar (TODAY > 0%)')}")

    print(f"   {BOLD}UCITS (0–10){RESET} : {tr('Оценява дългосрочен тренд с отстъпка при подкрепа (0 т., ако е под MA200):', 'Evaluates long-term uptrend pullback entry (0 pts if below MA200):')}")
    print(f"                  • +1..2 {tr('т.', 'pts')}: {tr('Над MA200 (+1 т. до +1.5%; +2 т. над +1.5%)', 'Above MA200 (+1 pt up to +1.5%; +2 pts above +1.5%)')}")
    print(f"                  • +1 {tr('т.', 'pt')}:     {tr('Възходящ наклон на MA200 спрямо преди 20 дни', 'Rising MA200 slope vs. 20 days ago')}")
    print(f"                  • +1..3 {tr('т.', 'pts')}: {tr('Отстъпка под MA20 (+3 т. за -3.5%..-0.5%; +2 т. за -5.5%..-3.5%; +1 т. до +2%)', 'Pullback vs MA20 (+3 pts for -3.5%..-0.5%; +2 pts for -5.5%..-3.5%; +1 pt up to +2%)')}")
    print(f"                  • +1..2 {tr('т.', 'pts')}: {tr('Близо до MA50 (+2 т. за 0%..+2.0%; +1 т. за -1.5%..0%)', 'Near MA50 (+2 pts for 0%..+2.0%; +1 pt for -1.5%..0%)')}")
    print(f"                  • +1 {tr('т.', 'pt')}:     {tr('Зелен дневен бар (потвърждение за спиране на спада)', 'Green daily bar (confirmation that pullback is stalling)')}")
    print(f"                  • +1 {tr('т.', 'pt')}:     {tr('RSI(14) в неутрална зона на отстъпка (38–52)', 'RSI(14) in healthy pullback zone (38–52)')}")
    
    print(f"\n{BOLD}6. {tr('Маркер [ROLL] в таблицата ФЮЧЪРСИ', '[ROLL] marker in FUTURES table')}:{RESET}")
    print(f"   {YELLOW}[ROLL]{RESET}            : {tr('Засечена смяна на тримесечен контракт (Triple Witching 3/6/9/12 и гап Open vs prev Close >= 0.35%); НОЩ/ДНЕС се смята спрямо Open на новия контракт, а MA20/50/200 още включват стария', 'Quarterly contract roll detected (Triple Witching 3/6/9/12 with Open vs prev Close gap >= 0.35%); OVERNIGHT/TODAY uses the new contract Open while MA20/50/200 still include the prior contract')}")
    
    print("-" * 82)

if __name__ == "__main__":
    configure_from_argv(sys.argv)
    parser = argparse.ArgumentParser(description="Macro market dashboard")
    add_ma_argument(parser)
    parser.add_argument("--sector-comparisons", type=Path, default=DEFAULT_SECTOR_COMPARISONS,
                        help="JSON file defining sector group comparisons")
    parser.add_argument("--legend", action="store_true",
                        help="Покажи легенда за цветовете и праговете в таблиците")
    args = parser.parse_args()
    if args.legend:
        print_macro_legend(ma_mode=args.ma)
        sys.exit(0)
    run_macro_dashboard(ma_mode=args.ma)
    run_sectors_section(ma_mode=args.ma, comparison_config=args.sector_comparisons)
    run_futures_section(ma_mode=args.ma)
    us_smh_price_to_eur()
