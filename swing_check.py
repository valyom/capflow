import argparse
import ast
import json
import os
import sys
import textwrap
import numpy as np
import pandas as pd
import yfinance as yf
 
from help_prints import (
    GREEN,
    YELLOW,
    CYAN,
    RED,
    BOLD,
    RESET,
    add_common_arguments,
    handle_common_arguments,
    pad_ansi,
)
from i18n import configure_from_argv, tr
from indicators import add_ma_argument, compute_indicators
from regime_cache import JournalRegimeCacheBackend, today_iso

def detect_consolidation(high: pd.Series, low: pd.Series, atr14: float, curr_p: float):
    best_box = None
    for lookback in (10, 15):
        if len(high) <= lookback + 1:
            continue
        box_high = float(high.iloc[-(lookback + 1):-1].max())
        box_low  = float(low.iloc[-(lookback + 1):-1].min())
        width_pct = (box_high - box_low) / box_low
        max_allowed_width = max(0.08, min(0.16, 3.2 * (atr14 / curr_p)))
        if width_pct <= max_allowed_width:
            best_box = (lookback, box_low, box_high, width_pct, True)
            break
    if best_box is None:
        lookback = 15
        box_high = float(high.iloc[-(lookback + 1):-1].max())
        box_low  = float(low.iloc[-(lookback + 1):-1].min())
        width_pct = (box_high - box_low) / box_low
        best_box = (lookback, box_low, box_high, width_pct, False)
    return best_box

def analyze_macro_structure(df: pd.DataFrame, entry_price: float, stop_dist: float) -> dict:
    """
    Проверява 2-годишния връх (2Y HIGH) и седмичната трендова структура (1W Стадий 2)
    върху 2-годишна дневна история без допълнителни заявки.
    """
    high = df["High"]
    high_2y = float(high.max())
    r_to_2y_high = (high_2y - entry_price) / stop_dist if stop_dist > 0 else 99.0

    # Ресемплираме дневните данни до седмични (петъчно затваряне)
    weekly_close = df["Close"].resample("W-FRI").last().dropna()
    is_weekly_uptrend = True
    weekly_note = ""

    if len(weekly_close) >= 25:
        w_sma20 = weekly_close.rolling(20).mean()
        curr_w_p = float(weekly_close.iloc[-1])
        curr_w_sma20 = float(w_sma20.iloc[-1])
        prev_w_sma20 = float(w_sma20.iloc[-5])  # преди 4 седмици
        w_slope = (curr_w_sma20 - prev_w_sma20) / prev_w_sma20 if prev_w_sma20 > 0 else 0.0

        # Седмичният тренд е валиден, ако цената е над седмичната SMA20 и тя сочи нагоре (> +0.5% за 4 седмици)
        if curr_w_p < curr_w_sma20 or w_slope < 0.005:
            is_weekly_uptrend = False
            weekly_note = tr("Слаб/плосък 1W тренд", "Weak/flat 1W trend")

    return {
        "high_2y": high_2y,
        "r_to_2y_high": r_to_2y_high,
        "is_weekly_uptrend": is_weekly_uptrend,
        "weekly_note": weekly_note,
    }

def analyze_volatility_quality(df: pd.DataFrame, vol_contraction: float, d20: float, d50: float, rsi_14: float) -> dict:
    """
    Разграничава истинската 'Свита пружина (VCP)' от 'Изтощение след рали'
    и маркира младите акции (< 210 / < 450 дни история).
    """
    bars_count = len(df)
    is_young_no_200 = bars_count < 210
    is_young_under_2y = bars_count < 450

    close = df["Close"]
    low = df["Low"]
    volume = df["Volume"]

    ret_20d = (float(close.iloc[-1]) / float(close.iloc[-21]) - 1.0) if bars_count >= 21 else 0.0
    higher_lows_in_base = True
    if bars_count >= 11:
        low_first_half = float(low.iloc[-11:-6].min())
        low_second_half = float(low.iloc[-6:-1].min())
        higher_lows_in_base = low_second_half >= (low_first_half * 0.992)

    vol_dry_up = True
    if bars_count >= 21:
        vol_5d = float(volume.iloc[-6:-1].mean())
        vol_20d = float(volume.iloc[-21:-1].mean())
        vol_dry_up = (vol_5d <= vol_20d * 1.05) if vol_20d > 0 else True

    # Изтощение: свиващ се ATR, но цената е избягала твърде далеч нагоре (далеч от SMA50, голям 20д ръст и висок RSI)
    is_exhaustion = (
        vol_contraction < 0.95
        and (
            (d50 > 0.115 and rsi_14 > 64.0)
            or (ret_20d > 0.22 and d20 > 0.035)
        )
    )

    is_true_vcp = (vol_contraction < 0.95) and (not is_exhaustion) and higher_lows_in_base and vol_dry_up

    return {
        "bars_count": bars_count,
        "is_young_no_200": is_young_no_200,
        "is_young_under_2y": is_young_under_2y,
        "ret_20d": ret_20d,
        "is_exhaustion": is_exhaustion,
        "is_true_vcp": is_true_vcp,
    }
def evaluate_swing_candidate(
    ticker: str,
    df: pd.DataFrame,
    risk_usd: float = 50.0,
    ma_mode: str = "ema",
    cfg: dict | None = None,
    max_pos_usd: float = 0.0,
) -> dict | None:
    if df is None or df.empty:
        return {"error": f"{RED}{tr('Няма данни за тикер', 'No data for ticker')} {ticker}{RESET}"}

    if len(df) < 21:
        return {"error": f"{YELLOW}{tr('Твърде кратка история (ново IPO): налични са само', 'Too little history (recent IPO): only')} {len(df)} {tr('дни. Изчакай поне 15–20 дни за изграждане на база!', 'days available. Wait at least 15–20 days to build a base!')}{RESET}"}

    ind = compute_indicators(df, ma_mode=ma_mode)
    if ind is None:
        return None

    close  = df["Close"]
    open_p = df["Open"]
    high   = df["High"]
    low    = df["Low"]
    volume = df["Volume"]

    curr_p    = float(close.iloc[-1])
    curr_open = float(open_p.iloc[-1])
    curr_high = float(high.iloc[-1])
    curr_low  = float(low.iloc[-1])
    curr_vol  = float(volume.iloc[-1])

    ma20, ma50, ma200 = ind.ma20, ind.ma50, ind.ma200
    d20  = curr_p / ma20 - 1.0
    d50  = curr_p / ma50 - 1.0
    d200 = curr_p / ma200 - 1.0

    tr1 = high - low
    tr2 = (high - close.shift(1)).abs()
    tr3 = (low - close.shift(1)).abs()
    true_range = pd.concat([tr1, tr2, tr3], axis=1).max(axis=1)
    atr14 = ind.atr14
    atr5  = float(true_range.iloc[-5:].mean())
    atr_pct = atr14 / curr_p
    vol_contraction = atr5 / atr14 if atr14 > 0 else 1.0

    avg_vol20 = float(volume.iloc[-21:-1].mean())
    rel_vol = curr_vol / avg_vol20 if avg_vol20 > 0 else 1.0

    bar_range = max(curr_high - curr_low, 1e-6)
    body_ratio = (curr_p - curr_open) / bar_range
    is_green_bar = curr_p >= curr_open
    is_strong_green_bar = (curr_p > curr_open) and (body_ratio >= 0.50)

    is_aligned = (ma20 > ma50) and (ma50 > ma200)
    rsi_14 = ind.rsi14
    vq = analyze_volatility_quality(df, vol_contraction, d20, d50, rsi_14)

    if atr_pct < 0.012:
        trend_status = f"{RED}{tr('Няма волатилност - изглежда в продажба', 'Seems Buyout')}{RESET}"
        trend_badge  = f"{RED}{tr('BUYOUT (<1.2%)', 'BUYOUT (<1.2%)')}{RESET}"
    elif curr_p > ma20 and curr_p > ma50 and curr_p > ma200 and d20 <= 0.09:
        if is_aligned:
            trend_status = f"{GREEN}{tr(f'СИЛЕН ВЪЗХОДЯЩ ТРЕНД (Подредени {ind.summary}, не е прегряла)', f'STRONG UPTREND (Aligned {ind.summary}, not overextended)')}{RESET}"
            trend_badge  = f"{GREEN}{tr('СИЛЕН ТРЕНД', 'STRONG TREND')}{RESET}"
        else:
            trend_status = f"{YELLOW}{tr(f'РАННО ВЪЗСТАНОВЯВАНЕ / РЕЙНДЖ (Над {ind.summary}, но средните не са напълно подредени)', f'EARLY RECOVERY / RANGE (Above {ind.summary}, but the averages are not fully aligned)')}{RESET}"
            trend_badge  = f"{YELLOW}{tr('РАНЕН / РЕЙНДЖ', 'EARLY / RANGE')}{RESET}"
    elif curr_p > ma50 and d20 > 0.09:
        trend_status = f"{YELLOW}{tr(f'ПРЕГРЯЛА НАД {ind.lbl20}', f'OVEREXTENDED ABOVE {ind.lbl20}')} ({d20:+.1%}) -> {tr('Твърде далеч от базата!', 'Too far extended from base!')}{RESET}"
        trend_badge  = f"{YELLOW}{tr('ПРЕГРЯЛА', 'EXTENDED')} {d20:+.0%}{RESET}"
    else:
        below = []
        if curr_p <= ma20:
            below.append(ind.lbl20)
        if curr_p <= ma50:
            below.append(ind.lbl50)
        if curr_p <= ma200:
            below.append(ind.lbl200)
        below_str = "/".join(below) if below else ind.summary
        trend_status = f"{RED}{tr(f'СЛАБ ТРЕНД (Под {below_str}) -> Избягвай дълги пробиви!', f'WEAK TREND (Below {below_str}) -> Avoid long breakouts!')}{RESET}"
        trend_badge  = f"{RED}{tr('СЛАБ ТРЕНД', 'WEAK TREND')}{RESET}"

    lookback, box_low, box_high, width_pct, is_tight = detect_consolidation(high, low, atr14, curr_p)
    breakout_pct = (curr_p - box_high) / box_high
    tl_lookback = int(cfg.get("tl_lookback", 105)) if cfg else 105
    tl_min_bars = int(cfg.get("tl_min_bars", 12)) if cfg else 12
    min_pole_ret = float(cfg.get("min_pole_ret", 0.0)) if cfg else 0.0
    tl_bo, tl_price, tl_pct = detect_trendline_breakout(
        high, close, lookback=tl_lookback, min_bars=tl_min_bars, min_pole_ret=min_pole_ret
    )
    
    is_tl_mode = bool(cfg and cfg.get("mode") == "trendline")
    min_tl_body = cfg.get("min_last_body", 0.10) if cfg else 0.10

    if is_tl_mode and tl_bo and curr_p > ma20 and curr_p >= ma50 * 0.97 and body_ratio >= min_tl_body:
        setup_status = (
            f"{GREEN}{BOLD}{tr('ПРОБИВ НА ТРЕНДЛИНИЯ!', 'TRENDLINE BREAKOUT!')}{RESET} "
            f"({tr('над низходяща линия', 'above downtrend line')} {tl_price:.2f} $ {tr('с', 'by')} +{tl_pct:.1%})"
        )
        setup_badge = f"{GREEN}{BOLD}{tr('ТРЕНДЛИНИЯ!', 'TRENDLINE!')}{RESET}"
        entry_mode = "ACTIVE_BREAKOUT"
    elif is_tight and curr_p > box_high and breakout_pct <= 0.04 and is_strong_green_bar:
        vol_note = (
            f"{GREEN}{tr('висок обем', 'high volume')} {rel_vol:.1f}x{RESET}"
            if rel_vol >= 1.15
            else f"{YELLOW}{tr('нормален обем', 'normal volume')} {rel_vol:.1f}x{RESET}"
        )
        setup_status = (
            f"{GREEN}{BOLD}{tr('АКТИВЕН BREAKOUT СИГНАЛ!', 'ACTIVE BREAKOUT SIGNAL!')}{RESET} "
            f"({tr('пробив', 'broke')} {box_high:.2f} $ {tr('с', 'by')} +{breakout_pct:.1%}, {vol_note})"
        )
        setup_badge = f"{GREEN}{BOLD}{tr('ПРОБИВ!', 'BREAKOUT!')} (+{breakout_pct:.1%}){RESET}"
        entry_mode = "ACTIVE_BREAKOUT"
    elif tl_bo and curr_p > ma20 and curr_p >= ma50 * 0.97 and body_ratio >= min_tl_body:
        setup_status = (
            f"{GREEN}{BOLD}{tr('ПРОБИВ НА ТРЕНДЛИНИЯ!', 'TRENDLINE BREAKOUT!')}{RESET} "
            f"({tr('над низходяща линия', 'above downtrend line')} {tl_price:.2f} $ {tr('с', 'by')} +{tl_pct:.1%})"
        )
        setup_badge = f"{GREEN}{BOLD}{tr('ТРЕНДЛИНИЯ!', 'TRENDLINE!')}{RESET}"
        entry_mode = "ACTIVE_BREAKOUT"
    elif is_tight and curr_p > box_high and breakout_pct > 0.04:
        setup_status = (
            f"{YELLOW}{tr('КЪСЕН ПРОБИВ (Избягал с', 'LATE BREAKOUT (Extended by')} +{breakout_pct:.1%} "
            f"{tr('над тавана', 'above ceiling')} {box_high:.2f} $) -> {tr('Не гони цената!', 'Do not chase!')}{RESET}"
        )
        setup_badge = f"{YELLOW}{tr('КЪСЕН', 'LATE')} (+{breakout_pct:.1%}){RESET}"
        entry_mode = "EXTENDED"
    elif is_tight and curr_p > box_high:
        setup_status = (
            f"{YELLOW}{tr('СЛАБ ПРОБИВ (Малко тяло / горна сянка над', 'WEAK BREAKOUT (Small body / upper wick above')} "
            f"{box_high:.2f} $) -> {tr('Изчакай силно затваряне!', 'Wait for a strong close!')}{RESET}"
        )
        setup_badge = f"{YELLOW}{tr('СЛАБ ПРОБИВ', 'WEAK BREAKOUT')}{RESET}"
        entry_mode = "WAIT_BREAKOUT"
    elif is_tight and box_low <= curr_p <= box_high:
        if vq["is_exhaustion"]:
            squeeze_txt = f"{YELLOW}{tr('ИЗТОЩЕНИЕ след рали (не е VCP!)', 'EXHAUSTION after rally (not VCP!)')}{CYAN}"
        elif vq["is_true_vcp"]:
            squeeze_txt = f"{GREEN}{tr('СВИТА ПРУЖИНА (VCP)', 'TIGHT SPRING (VCP)')}{CYAN}"
        elif vol_contraction < 0.95:
            squeeze_txt = tr("волатилността се свива", "volatility contracting")
        else:
            squeeze_txt = tr("стабилна база", "steady base")
        setup_status = (
            f"{CYAN}{tr('ГОТОВА КОНСОЛИДАЦИЯ', 'READY CONSOLIDATION')} ({lookback}{tr('д.', 'd')}: "
            f"{box_low:.2f} $ - {box_high:.2f} $, {tr('ширина', 'width')} {width_pct:.1%}, {squeeze_txt}) "
            f"-> {tr('Сложи Buy Stop над', 'Set Buy Stop above')} {box_high:.2f} ${RESET}"
        )
        setup_badge = f"{CYAN}{tr('БАЗА', 'BASE')} {lookback}{tr('д', 'd')} ({width_pct:.1%}){RESET}"
        entry_mode = "WAIT_BREAKOUT"
    elif curr_p < box_low:
        setup_status = f"{RED}{tr('ПРОБИВ НАДОЛУ под базата', 'DOWNSIDE BREAKDOWN below base')} ({box_low:.2f} $) -> {tr('НЕ купувай!', 'Do NOT buy!')}{RESET}"
        setup_badge  = f"{RED}{tr('ПРОБИВ НАДОЛУ', 'BREAKDOWN')}{RESET}"
        entry_mode   = "AVOID"
    else:
        setup_status = f"{RED}{tr('НЯМА ТЯСНА КОНСОЛИДАЦИЯ (Широк диапазон', 'NO TIGHT CONSOLIDATION (Wide range')} {lookback}{tr('д.', 'd')}: {width_pct:.1%}){RESET}"
        setup_badge  = f"{RED}{tr('ШИРОКА', 'WIDE')} ({width_pct:.1%}){RESET}"
        entry_mode   = "AVOID"

    buffer = max(0.10, round(curr_p * 0.001, 2))
    if entry_mode == "ACTIVE_BREAKOUT":
        entry_price = curr_p
        order_label = tr(
            f"Market / Marketable Limit (таван {curr_p * 1.003:.2f} $)",
            f"Market / Marketable Limit (cap {curr_p * 1.003:.2f} $)",
        )
    else:
        entry_price = round(box_high + buffer, 2)
        order_label = tr(
            f"Buy Stop (STP) на {entry_price:.2f} $",
            f"Buy Stop (STP) at {entry_price:.2f} $",
        )

    stress_atr_mult = 1.25 if (rsi_14 > 68.0 or atr_pct > 0.045) else 1.0
    structural_sl = round(box_low - buffer, 2)
    uses_trendline_stop = (is_tl_mode and tl_bo) or (not is_tight and tl_bo)
    base_atr_mult = 1.25 if uses_trendline_stop else (1.0 if is_tight else 1.5)
    atr_mult = base_atr_mult * stress_atr_mult
    min_atr_sl = round(entry_price - atr_mult * atr14, 2)
    if uses_trendline_stop:
        low_5d = float(low.iloc[-6:-1].min())
        stop_price = round(max(low_5d - 0.05, entry_price - atr_mult * atr14), 2)
    elif is_tight:
        stop_price = min(structural_sl, min_atr_sl)
    else:
        stop_price = round(entry_price - atr_mult * atr14, 2)

    stop_dist = max(entry_price - stop_price, 0.01)
    stop_pct  = stop_dist / entry_price
    tp_2r     = entry_price + (2.0 * stop_dist)
    tp_3r     = entry_price + (3.0 * stop_dist)

    raw_shares = int(risk_usd / stop_dist)
    if max_pos_usd > 0 and entry_price > 0:
        cap_shares = int(max_pos_usd / entry_price)
        shares = min(raw_shares, cap_shares)
    else:
        shares = raw_shares

    max_allowed_stop = cfg.get("max_stop_pct", 0.08) if cfg else 0.08
    sl_warning = (
        f" {RED}[{tr('ВНИМАНИЕ: Твърде широк стоп', 'WARNING: Stop too wide')} > {max_allowed_stop:.0%}!]{RESET}"
        if stop_pct > max_allowed_stop
        else ""
    )
    if max_pos_usd > 0 and shares < raw_shares:
        sl_warning += f" {YELLOW}[{tr('Ограничен от таван', 'Capped by max-pos')} {max_pos_usd:,.0f} $]{RESET}"
    
    high_120d = float(high.iloc[-120:].max()) if len(high) >= 120 else float(high.max()) 
    r_to_6m_high = (high_120d - entry_price) / stop_dist
    macro = analyze_macro_structure(df, entry_price, stop_dist)
    high_2y = macro["high_2y"]
    r_to_2y_high = macro["r_to_2y_high"]

    if high_2y <= entry_price:
        if vq["is_young_no_200"]:
            overhead_note  = f" | {YELLOW}{tr('Нов IPO връх над', 'New IPO high above')} {high_2y:.2f} $ [{tr('МЛАДА АКЦИЯ', 'YOUNG STOCK')}: {vq['bars_count']}{tr('д, без SMA200', 'd, no SMA200')}]{RESET}"
            overhead_badge = f"{YELLOW}{tr('НОВ IPO ВРЪХ', 'NEW IPO HIGH')}{RESET}"
        elif vq["is_young_under_2y"]:
            overhead_note  = f" | {YELLOW}{tr('Нов връх над', 'New high above')} {high_2y:.2f} $ [{vq['bars_count']}{tr('д < 2Г история', 'd < 2Y history')}]{RESET}"
            overhead_badge = f"{YELLOW}{tr('НОВ ВРЪХ (<2Г)', 'NEW HIGH (<2Y)')}{RESET}"
        else:
            overhead_note  = f" | {GREEN}{tr('Нов 2Г пробив над', 'New 2Y breakout above')} {high_2y:.2f} ${RESET}"
            overhead_badge = f"{GREEN}{tr('НОВ 2Г ВРЪХ', 'NEW 2Y HIGH')}{RESET}"
    elif r_to_2y_high < 1.5:
        overhead_note  = f" | {RED}{tr('Стар 2Г таван отгоре', 'Overhead 2Y ceiling')}: {high_2y:.2f} $ (+{r_to_2y_high:.2f}R < 1.5R!){RESET}"
        overhead_badge = f"{RED}2Г +{r_to_2y_high:.2f}R!{RESET}"
    elif high_120d <= entry_price:
        overhead_note  = f" | {GREEN}{tr('Нов 6м пробив (до 2Г връх', 'New 6M breakout (room to 2Y')}: {high_2y:.2f} $, +{r_to_2y_high:.2f}R){RESET}"
        overhead_badge = f"{GREEN}6М / +{r_to_2y_high:.1f}R{RESET}"
    elif r_to_6m_high < 1.5:
        overhead_note  = f" | {YELLOW}{tr('Стар 6м връх отгоре', 'Overhead 6M high')}: {high_120d:.2f} $ (+{r_to_6m_high:.2f}R < 1.5R!){RESET}"
        overhead_badge = f"{YELLOW}6М +{r_to_6m_high:.2f}R{RESET}"
    else:
        overhead_note  = f" | {GREEN}{tr('Свободен път до 2Г връх', 'Room to 2Y high')}: {high_2y:.2f} $ (+{r_to_2y_high:.2f}R){RESET}"
        overhead_badge = f"{GREEN}+{r_to_2y_high:.2f}R {tr('чист', 'clear')}{RESET}"

    if not macro["is_weekly_uptrend"]:
        overhead_note += f" | {RED}[1W: {macro['weekly_note']}]{RESET}"


    return {
        "ticker": ticker.upper(), "risk_usd": risk_usd, "curr_p": curr_p, "ind": ind,
        "ma20": ma20, "ma50": ma50, "ma200": ma200, "d20": d20, "d50": d50, "d200": d200,
        "atr14": atr14, "atr_pct": atr_pct, "vol_contraction": vol_contraction, "rsi_14": rsi_14,
        "body_ratio": body_ratio, "is_green_bar": is_green_bar, "rel_vol": rel_vol,
        "trend_status": trend_status, "trend_badge": trend_badge,
        "overhead_note": overhead_note, "overhead_badge": overhead_badge,
        "setup_status": setup_status, "setup_badge": setup_badge,
        "order_label": order_label, "entry_price": entry_price, "stop_price": stop_price,
        "stop_dist": stop_dist, "stop_pct": stop_pct, "atr_mult": atr_mult, "sl_warning": sl_warning,
        "tp_2r": tp_2r, "tp_3r": tp_3r, "shares": shares,
    }

def print_single_report(res: dict, is_live_bar:bool) -> None:
    if "error" in res:
        print(res["error"])
        return
    ind = res["ind"]
    vol_warn = (
        f" {YELLOW}[!] {tr('нисък обем < 0.35x — възможна незатворена сесия, пробвай --bars-back 1', 'low vol < 0.35x — likely open session, try --bars-back 1')}{RESET}"
        if not is_live_bar and res["rel_vol"] < 0.35
        else ""
    )
    print(f"\n{BOLD}=== {tr('BREAKOUT / TREND ОЦЕНКА ЗА', 'BREAKOUT / TREND ANALYSIS FOR')}: {res['ticker']} ==={RESET}")
    print(f"{tr('Текуща цена', 'Current price')}  : {BOLD}{res['curr_p']:.2f} ${RESET} | ATR(14): {res['atr14']:.2f} $ ({res['atr_pct']:.1%}) | {tr('Свиване ATR5/14', 'ATR5/14 squeeze')}: {res['vol_contraction']:.2f}x | RSI(14): {res['rsi_14']:.1f}")
    print(f"{tr('Пълзящи средни', 'Moving averages')} ({ind.summary}): vs {ind.lbl20}: {res['d20']:+.1%} ({res['ma20']:.2f}) | vs {ind.lbl50}: {res['d50']:+.1%} ({res['ma50']:.2f}) | vs {ind.lbl200}: {res['d200']:+.1%} ({res['ma200']:.2f})")
    print(f"{tr('Последен бар', 'Last candle')}   : {tr('Тяло', 'Body')} {res['body_ratio']:+.0%} | {tr('Относителен обем', 'Rel. Volume')}: {res['rel_vol']:.2f}x{vol_warn}")
    print(f"{tr('Тренд статус', 'Trend status')} : {res['trend_status']}{res['overhead_note']}")
    print(f"{tr('База / Пробив', 'Base / Breakout')}: {res['setup_status']}")
    print("-" * 68)
    print(f"{BOLD}{tr('План за вход в пробив (Риск 1R', 'Breakout entry plan (1R risk')} = {res['risk_usd']:.0f} $):{RESET}")
    print(f"  - {tr('Тип поръчка', 'Order type')}     : {CYAN}{res['order_label']}{RESET}")
    print(f"  - {tr('Входна цена', 'Entry price')}    : {BOLD}{res['entry_price']:.2f} ${RESET}")
    print(f"  - {tr('Технически SL', 'Technical SL')}   : {RED}{res['stop_price']:.2f} ${RESET} (-{res['stop_dist']:.2f} $ / -{res['stop_pct']:.1%}, {res['atr_mult']:.2f}x ATR){res['sl_warning']}")
    print(f"  - {tr('Частичен TP 2R', 'Partial TP 2R')} : {GREEN}{res['tp_2r']:.2f} ${RESET} ({tr('продай 50%, премести SL на 0', 'sell 50%, move SL to BE')})")
    print(f"  - {tr('Основен TP 3R', 'Main TP 3R')}   : {GREEN}{res['tp_3r']:.2f} ${RESET}")
    print(f"  - {tr('Оптимален обем', 'Optimal size')} : {BOLD}{res['shares']} {tr('акции', 'shares')}{RESET} ({tr('Позиция', 'Position')}: ~{res['shares'] * res['entry_price']:,.0f} $)")


def print_candidates_table(
    results: list[dict], strategy_name: str, risk_usd: float, include_reason: bool = False
) -> None:
    valid = [r for r in results if r and "error" not in r]
    if not valid:
        return

    print(f"\n{BOLD}=== {tr('SWING СКРИЙНИНГ', 'SWING SCREENING')} ({tr('СТРАТЕГИЯ', 'STRATEGY')}: {strategy_name.upper()} | {tr('РИСК 1R', '1R RISK')} = {risk_usd:.0f} $) ==={RESET}")
    reason_width = 68
    sep = "-" * (125 + (reason_width + 3 if include_reason else 0))
    print(sep)
    hdr = (
        f"{pad_ansi(tr('ТИКЕР', 'TICKER'), 6)} | "
        f"{pad_ansi(tr('СИГНАЛ', 'SIGNAL'), 6)} | "
        f"{pad_ansi(tr('ЦЕНА', 'PRICE'), 8, '>')} | "
        f"{pad_ansi(tr('ATR% (СВИВ)', 'ATR% (SQZ)'), 12)} | "
        f"{pad_ansi('RSI', 5, '>')} | "
        f"{pad_ansi(tr('БАР (ОБЕМ)', 'BAR (VOL)'), 12)} | "
        f"{pad_ansi(tr('ТРЕНД СТАТУС', 'TREND STATUS'), 14)} | "
        f"{pad_ansi(tr('6М/2Г ВРЪХ', '6M/2Y HIGH'), 12)} | "
        f"{pad_ansi(tr('БАЗА / ПРОБИВ', 'BASE / BREAKOUT'), 22)}"
        + (f" | {pad_ansi(tr('ПРИЧИНА', 'REASON'), reason_width)}" if include_reason else "")
    )
    print(hdr)
    print(sep)

    for r in valid:
        is_match = r.get("is_match", False)
        sig_txt = f"{GREEN}{BOLD}{tr('ДА', 'YES')}{RESET}" if is_match else f"{RED}{tr('НЕ', 'NO')}{RESET}"

        sqz_col = GREEN if r["vol_contraction"] < 0.95 else YELLOW
        atr_txt = f"{r['atr_pct']:4.1%} ({sqz_col}{r['vol_contraction']:.2f}x{RESET})"

        body_col = GREEN if r["is_green_bar"] else RED
        vol_col = GREEN if r["rel_vol"] >= 1.15 else (YELLOW if r["rel_vol"] < 0.70 else "")
        vol_end = RESET if vol_col else ""
        bar_txt = f"{body_col}{abs(r['body_ratio']):>3.0%}{RESET} ({vol_col}{r['rel_vol']:.1f}x{vol_end})"

        row = (
            f"{BOLD}{pad_ansi(r['ticker'], 6)}{RESET} | "
            f"{pad_ansi(sig_txt, 6)} | "
            f"{r['curr_p']:>8.2f} | "
            f"{pad_ansi(atr_txt, 12)} | "
            f"{r['rsi_14']:>5.1f} | "
            f"{pad_ansi(bar_txt, 12)} | "
            f"{pad_ansi(r['trend_badge'], 14)} | "
            f"{pad_ansi(r['overhead_badge'], 12)} | "
            f"{pad_ansi(r['setup_badge'], 22)}"
        )
        if include_reason:
            reason = textwrap.shorten(r.get("reject_reason") or "", width=reason_width, placeholder="…")
            row += f" | {pad_ansi(reason, reason_width)}"
        print(row)
    print(sep)


def print_rejections_table(rejections: list[dict], title: str) -> None:
    if not rejections:
        return

    ticker_width = 10
    reason_width = 72
    sep = "-" * (ticker_width + reason_width + 7)
    print(f"\n{BOLD}=== {title} ==={RESET}")
    print(sep)
    print(f"{pad_ansi(tr('ТИКЕР', 'TICKER'), ticker_width)} | {pad_ansi(tr('ПРИЧИНА', 'REASON'), reason_width)}")
    print(sep)
    for item in rejections:
        reason = textwrap.shorten(item["reason"], width=reason_width, placeholder="…")
        print(f"{pad_ansi(item['ticker'], ticker_width)} | {pad_ansi(reason, reason_width)}")
    print(sep)

def detect_trendline_breakout(
    high: pd.Series,
    close: pd.Series,
    lookback: int = 105,
    min_bars: int = 12,
    min_pole_ret: float = 0.0,
) -> tuple[bool, float, float]:
    """
    Намира външната низходяща линия на съпротива по върховете в последните `lookback` дни
    и проверява за пресен пробив над нея (с опционален предходен импулс `min_pole_ret`).
    """
    if len(high) < lookback + 5:
        return False, 0.0, 0.0

    window = high.iloc[-(lookback + 1):-1].to_numpy(dtype=float)
    n = len(window)
    if n <= min_bars + 2:
        return False, 0.0, 0.0

    # 1. Главният връх в прозореца (поне min_bars дни назад)
    p1_idx = int(np.argmax(window[:-min_bars]))
    p1_val = float(window[p1_idx])

    if min_pole_ret > 0.0:
        pole_end_pos = len(close) - (lookback + 1) + p1_idx
        pole_start_pos = max(0, pole_end_pos - 20)
        if pole_end_pos > pole_start_pos:
            pole_low = float(close.iloc[pole_start_pos:pole_end_pos + 1].min())
            if pole_low <= 0 or (p1_val / pole_low - 1.0) < min_pole_ret:
                return False, 0.0, 0.0

    # 2. Търсим валидна низходяща линия към по-нисък връх след p1_idx
    min_step = min(5, max(2, min_bars // 2))
    best_slope = None
    best_intercept = None
    for j in range(p1_idx + min_step, n - 1):
        p2_val = float(window[j])
        if p2_val >= p1_val * 0.99:
            continue
        slope = (p2_val - p1_val) / (j - p1_idx)
        intercept = p1_val - slope * p1_idx
        xs = np.arange(p1_idx, n)
        line_vals = slope * xs + intercept
        if int(np.sum(window[p1_idx:] > line_vals * 1.02)) <= 1:
            best_slope = slope
            best_intercept = intercept

    if best_slope is None:
        return False, 0.0, 0.0

    tl_today = float(best_slope * n + best_intercept)
    tl_prev = float(best_slope * (n - 3) + best_intercept)
    curr_p = float(close.iloc[-1])

    was_below = float(close.iloc[-4:-1].min()) <= tl_prev * 1.01
    bo_pct = (curr_p - tl_today) / tl_today if tl_today > 0 else 0.0

    if was_below and curr_p > tl_today and 0.0 <= bo_pct <= 0.08:
        return True, tl_today, bo_pct

    return False, tl_today, bo_pct

def classify_swing_candidate(
    df: pd.DataFrame,
    risk_usd: float = 20.0,
    cfg: dict | None = None,
    ma_mode: str = "ema",
    max_pos_usd: float = 0.0,
) -> tuple[bool, bool, str | None]:
    if cfg is None:
        cfg = STRATEGIES["balanced"]

    if df.empty or len(df) < 25:
        return False, False, tr("Недостатъчна история: нужни са поне 25 валидни сесии", "Insufficient history: at least 25 valid sessions are required")

    if isinstance(df.columns, pd.MultiIndex):
        df = df.droplevel(0, axis=1) if "Close" not in df.columns.get_level_values(0) else df

    df = df.dropna(subset=["Open", "High", "Low", "Close", "Volume"])
    if len(df) < 25:
        return False, False, tr("Недостатъчни валидни OHLCV данни: нужни са поне 25 сесии", "Insufficient valid OHLCV data: at least 25 sessions are required")

    ind = compute_indicators(df, ma_mode=ma_mode)
    if ind is None:
        return False, False, tr("Индикаторите не могат да бъдат изчислени от наличните данни", "Indicators could not be calculated from the available data")

    open_p = df["Open"]
    high   = df["High"]
    low    = df["Low"]
    close  = df["Close"]
    volume = df["Volume"]

    curr_p = float(close.iloc[-1])
    ma20, ma50, ma200 = ind.ma20, ind.ma50, ind.ma200
    d20 = curr_p / ma20 - 1.0
    is_tl_mode = cfg.get("mode") == "trendline"

    high_120d = float(high.iloc[-120:].max()) if len(high) >= 120 else float(high.max())
    dist_from_6m_high = (high_120d - curr_p) / high_120d
    range_25d = (float(high.iloc[-25:].max()) - float(low.iloc[-25:].min())) / float(low.iloc[-25:].min())

    min_dist_6m = cfg.get("min_dist_6m", 0.0)
    max_dist_6m = cfg.get("max_dist_6m", 1.0)
    max_range_25d = cfg.get("max_range_25d", 1.0)
    if dist_from_6m_high < min_dist_6m:
        return False, False, tr(
            f"Общ филтър: дистанцията до 6м връх е под минимума ({dist_from_6m_high:.1%}; минимум {min_dist_6m:.1%})",
            f"General filter: distance to 6M high is below minimum ({dist_from_6m_high:.1%}; minimum {min_dist_6m:.1%})",
        )
    if dist_from_6m_high > max_dist_6m:
        return False, False, tr(
            f"Общ филтър: твърде далеч от 6м връх ({dist_from_6m_high:.1%}; максимум {max_dist_6m:.1%})",
            f"General filter: too far from 6M high ({dist_from_6m_high:.1%}; maximum {max_dist_6m:.1%})",
        )
    if range_25d > max_range_25d:
        return False, False, tr(
            f"Общ филтър: 25д диапазонът е твърде широк ({range_25d:.1%}; максимум {max_range_25d:.1%})",
            f"General filter: 25D range is too wide ({range_25d:.1%}; maximum {max_range_25d:.1%})",
        )

    above_200 = (curr_p > ma200) if not is_tl_mode else True
    above_50  = (curr_p >= ma50 * 0.97) if is_tl_mode else (curr_p > ma50)
    if curr_p <= ma20:
        return False, False, tr("Тренд: цената не е над MA20", "Trend: price is not above MA20")
    if not above_50:
        return False, False, tr("Тренд: цената не е над/около MA50", "Trend: price is not above/near MA50")
    if not above_200:
        return False, False, tr("Тренд: цената не е над MA200", "Trend: price is not above MA200")
    if d20 > cfg["max_d20"]:
        return False, False, tr(
            f"Тренд: цената е твърде удължена над MA20 ({d20:.1%}; максимум {cfg['max_d20']:.1%})",
            f"Trend: price is too extended above MA20 ({d20:.1%}; maximum {cfg['max_d20']:.1%})",
        )

    is_aligned = (ma20 > ma50) and (ma50 > ma200)
    if cfg.get("require_aligned", True) and not is_aligned:
        return False, False, tr("Тренд: MA20, MA50 и MA200 не са подредени възходящо", "Trend: MA20, MA50, and MA200 are not aligned upward")

    if len(close) >= 70:
        ma50_series = close.rolling(50).mean() if ma_mode in ("sma", "hybrid") else close.ewm(span=50, adjust=False).mean()
        ma50_20d_ago = float(ma50_series.iloc[-21])
        if ma50_20d_ago > 0:
            ma50_slope = (ma50 - ma50_20d_ago) / ma50_20d_ago
            min_slope = cfg.get("min_ma50_slope", -0.04 if is_tl_mode else 0.008)
            if ma50_slope < min_slope:
                return False, False, tr(
                    f"Тренд: наклонът на MA50 е слаб ({ma50_slope:.1%}; минимум {min_slope:.1%})",
                    f"Trend: MA50 slope is weak ({ma50_slope:.1%}; minimum {min_slope:.1%})",
                )
    prev_close = close.shift(1)
    true_range = pd.concat([
        high - low,
        (high - prev_close).abs(),
        (low - prev_close).abs(),
    ], axis=1).max(axis=1)

    atr14 = ind.atr14
    atr_pct = atr14 / curr_p
    if pd.isna(atr14) or atr14 <= 0:
        return False, False, tr("Волатилност: ATR(14) не може да бъде изчислен", "Volatility: ATR(14) could not be calculated")
    min_atr_pct = cfg.get("min_atr_pct", 0.012)
    max_atr_pct = cfg.get("max_atr_pct", 0.10)
    if atr_pct < min_atr_pct or atr_pct > max_atr_pct:
        return False, False, tr(
            f"Волатилност: ATR% е извън диапазона ({atr_pct:.1%}; {min_atr_pct:.1%}–{max_atr_pct:.1%})",
            f"Volatility: ATR% is outside range ({atr_pct:.1%}; {min_atr_pct:.1%}–{max_atr_pct:.1%})",
        )

    atr5 = float(true_range.iloc[-5:].mean())
    atr_ratio = atr5 / atr14
    stress_atr_mult = 1.25 if (ind.rsi14 > 68.0 or atr_pct > 0.045) else 1.0
    avg_vol20 = float(volume.iloc[-21:-1].mean())

    bar_range = max(float(high.iloc[-1]) - float(low.iloc[-1]), 1e-6)
    last_body = (float(close.iloc[-1]) - float(open_p.iloc[-1])) / bar_range
    if last_body < cfg.get("min_last_body", -0.35):
        return False, False, tr("Последният бар е твърде слаб или има силно отхвърляне от върха", "Last bar is too weak or shows strong rejection from the high")

    min_price = cfg.get("min_price")
    max_price = cfg.get("max_price")
    if min_price is not None and curr_p < float(min_price):
        return False, False, tr(
            f"Цена: {curr_p:.2f} $ е под минимума ({float(min_price):.2f} $)",
            f"Price: {curr_p:.2f} $ is below minimum ({float(min_price):.2f} $)",
        )
    if max_price is not None and curr_p > float(max_price):
        return False, False, tr(
            f"Цена: {curr_p:.2f} $ е над максимума ({float(max_price):.2f} $)",
            f"Price: {curr_p:.2f} $ is above maximum ({float(max_price):.2f} $)",
        )

    min_close_pos = cfg.get("min_close_pos")
    if min_close_pos is not None:
        close_pos = (float(close.iloc[-1]) - float(low.iloc[-1])) / bar_range
        if close_pos < float(min_close_pos):
            return False, False, tr(
                f"Затваряне в бара: {close_pos:.0%} (минимум {float(min_close_pos):.0%})",
                f"Bar close position: {close_pos:.0%} (minimum {float(min_close_pos):.0%})",
            )

    if is_tl_mode:
        tl_lookback = int(cfg.get("tl_lookback", 105))
        tl_min_bars = int(cfg.get("tl_min_bars", 12))
        min_pole_ret = float(cfg.get("min_pole_ret", 0.0))
        tl_bo, tl_price, tl_pct = detect_trendline_breakout(
            high, close, lookback=tl_lookback, min_bars=tl_min_bars, min_pole_ret=min_pole_ret
        )
        max_tl_bo = float(cfg.get("max_breakout_pct", 0.05))
        if not tl_bo or tl_pct > max_tl_bo:
            return False, False, tr(
                "Стратегия трендлиния/флаг: няма пресен пробив над низходящата линия",
                "Trendline/flag strategy: no fresh break above the downtrend line",
            )
        flag_low = float(low.iloc[-(tl_min_bars + 1):-1].min())
        stop_price = max(flag_low - 0.05, curr_p - 1.25 * stress_atr_mult * atr14)
        stop_dist = curr_p - stop_price
        stop_pct = stop_dist / curr_p
        raw_shares = int(risk_usd / stop_dist) if stop_dist > 0 else 0
        shares = min(raw_shares, int(max_pos_usd / curr_p)) if (max_pos_usd > 0 and curr_p > 0) else raw_shares
        if stop_pct > cfg["max_stop_pct"]:
            return False, False, tr(
                f"Риск: стопът е твърде широк ({stop_pct:.1%}; максимум {cfg['max_stop_pct']:.1%})",
                f"Risk: stop is too wide ({stop_pct:.1%}; maximum {cfg['max_stop_pct']:.1%})",
            )
        if shares < 1:
            return False, False, tr(
                "Риск: при зададения риск/лимит не може да се купи поне 1 акция",
                "Risk: position size is less than 1 share at the configured risk/cap",
            )
        return True, False, None
    elif avg_vol20 > 0:
        for i in range(-10, 0):
            b_range = float(high.iloc[i] - low.iloc[i])
            close_pos = (float(close.iloc[i]) - float(low.iloc[i])) / b_range if b_range > 0 else 0.5
            is_red = float(close.iloc[i]) < float(open_p.iloc[i])
            rel_vol = float(volume.iloc[i]) / avg_vol20
            if is_red and rel_vol > 2.5 and close_pos < 0.45:
                return False, False, tr("Обем: силен червен бар с продажби през последните 10 сесии", "Volume: heavy selling on a high-volume red bar in the last 10 sessions")

    high_10d = float(high.iloc[-11:-1].max())
    low_10d  = float(low.iloc[-11:-1].min())
    range_10d = (high_10d - low_10d) / low_10d

    high_5d = float(high.iloc[-6:-1].max())
    low_5d  = float(low.iloc[-6:-1].min())
    range_5d = (high_5d - low_5d) / low_5d

    dist_to_high = (high_10d - curr_p) / high_10d
    max_bo = cfg.get("max_breakout_pct", 0.035)

    cond_base = (range_10d <= cfg["max_range_10d"]) and (-max_bo <= dist_to_high <= cfg["max_dist_base"])
    cond_handle = (
        (range_5d <= cfg["max_range_5d"])
        and (-max_bo <= dist_to_high <= cfg["max_dist_handle"])
        and (atr_ratio <= cfg["max_atr_ratio"])
    )

    vq = analyze_volatility_quality(df, atr_ratio, d20, curr_p / ma50 - 1.0, ind.rsi14)
    if vq["is_exhaustion"] and cfg.get("block_exhaustion", True):
        return False, False, tr("Волатилност: свиването е след изтощително рали", "Volatility: contraction follows an exhaustion rally")

    if not (cond_base or cond_handle):
        return False, False, tr(
            f"Стратегия: няма достатъчно стегната база или дръжка (10д диапазон {range_10d:.1%}, 5д диапазон {range_5d:.1%}, дистанция от връх {dist_to_high:.1%})",
            f"Strategy: no sufficiently tight base or handle (10D range {range_10d:.1%}, 5D range {range_5d:.1%}, distance from high {dist_to_high:.1%})",
        )

    entry_price = max(curr_p, high_10d + 0.01)
    if cond_base:
        stop_price = low_10d - 0.10
    else:
        stop_price = max(low_5d - 0.05, entry_price - 1.25 * stress_atr_mult * atr14)

    stop_dist = entry_price - stop_price
    stop_pct = stop_dist / entry_price
    raw_shares = int(risk_usd / stop_dist) if stop_dist > 0 else 0
    shares = min(raw_shares, int(max_pos_usd / entry_price)) if (max_pos_usd > 0 and entry_price > 0) else raw_shares

    if not (stop_pct <= cfg["max_stop_pct"] and shares >= 1):
        if stop_pct > cfg["max_stop_pct"]:
            return False, False, tr(
                f"Риск: стопът е твърде широк ({stop_pct:.1%}; максимум {cfg['max_stop_pct']:.1%})",
                f"Risk: stop is too wide ({stop_pct:.1%}; maximum {cfg['max_stop_pct']:.1%})",
            )
        return False, False, tr("Риск: при зададения риск/лимит не може да се купи поне 1 акция", "Risk: position size is less than 1 share at the configured risk/cap")

    macro = analyze_macro_structure(df, entry_price, stop_dist)
    min_r_to_2y = cfg.get("min_r_to_2y_high", 1.5)
    if macro["high_2y"] > entry_price and macro["r_to_2y_high"] < min_r_to_2y:
        return False, False, tr(
            f"Макро: недостатъчен потенциал до 2г връх ({macro['r_to_2y_high']:.1f}R; минимум {min_r_to_2y:.1f}R)",
            f"Macro: insufficient reward to 2Y high ({macro['r_to_2y_high']:.1f}R; minimum {min_r_to_2y:.1f}R)",
        )
    if cfg.get("require_weekly_uptrend", True) and not macro["is_weekly_uptrend"]:
        return False, False, tr("Макро: седмичният тренд не е възходящ", "Macro: weekly trend is not upward")

    return cond_base, cond_handle, None


def read_strategies_cfg() -> dict:
    cfg_file = os.path.join("cfg", "strategies.json")
    try:
        with open(cfg_file, "r", encoding="utf-8") as f:
            contents = f.read()

        # The config is Python-style (assignment and comments), despite the
        # .json extension. Accept plain JSON too, then unwrap parameter entries
        # written as {"value": ..., "descr": ...} for the scanner.
        try:
            cfg = json.loads(contents)
        except json.JSONDecodeError:
            module = ast.parse(contents, filename=cfg_file)
            assignment = next(
                node for node in module.body
                if isinstance(node, ast.Assign)
                and any(isinstance(target, ast.Name) and target.id == "STRATEGIES" for target in node.targets)
            )
            cfg = ast.literal_eval(assignment.value)

        for strategy in cfg.values():
            for key, setting in strategy.items():
                if isinstance(setting, dict) and "value" in setting:
                    strategy[key] = setting["value"]
        return cfg
    except Exception as e:
        print(f"{RED}{tr('Грешка при четене на конфигурационния файл', 'Error reading strategies config file')}: {e}{RESET}")
        return {}
    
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

def _extract_ticker_df(data: pd.DataFrame, ticker: str, single_mode: bool) -> pd.DataFrame:
    if data is None or data.empty:
        return pd.DataFrame()
    if single_mode or not isinstance(data.columns, pd.MultiIndex):
        return data
    for level in range(data.columns.nlevels):
        if ticker in data.columns.get_level_values(level):
            return data.xs(ticker, axis=1, level=level, drop_level=True)
    return pd.DataFrame()


if __name__ == "__main__":
    STRATEGIES = read_strategies_cfg()

    configure_from_argv(sys.argv)
    parser = argparse.ArgumentParser(description="Swing Breakout Scanner")
    add_common_arguments(parser)
    parser.add_argument("ticker", nargs="*", help="Един или повече тикери за технически план без стратегия (напр. MU NVDA ANET)")
    parser.add_argument(
        "--tickers",
        nargs="+",
        metavar="TICKER",
        help="Скрийнинг на списък от тикери в компактна таблица (изисква --strategy)",
    )
    parser.add_argument("--risk", type=float, default=20.0, help="1R risk in USD (default: 20)")
    parser.add_argument(
        "--max-pos",
        type=float,
        default=0.0,
        help="Максимален размер на позиция в USD (0 = без ограничение; напр. 1350 за 25%% от 5000 EUR)",
    )
    parser.add_argument(
        "--strategy",
        choices=list(STRATEGIES.keys()),
        default=None,
        help=tr(
            f"Стратегия за филтрация (задължителна при --tickers): {', '.join(STRATEGIES)}",
            f"Screening strategy (required with --tickers): {', '.join(STRATEGIES)}",
        ),
    )
    parser.add_argument(
        "--as-of",
        default=None,
        help="Исторически тест към конкретна дата YYYY-MM-DD (напр. --as-of 2026-11-26)",
    )
    parser.add_argument(
        "--bars-back",
        type=int,
        default=0,
        help="Отрежи последните N търговски дни за тест назад във времето (напр. --bars-back 1)",
    )
    parser.add_argument("--all", action="store_true", help="Показва всички подадени тикери в таблицата, дори извън филтъра")
    parser.add_argument(
        "--details",
        action="store_true",
        help="При --tickers отпечатва и детайлните планове за кандидатите със СИГНАЛ = ДА",
    )
    parser.add_argument(
        "--regime",
        type=int,
        default=None,
        help="Ръчно подаване на пазарния режим 0..5 (иначе чете днешния запис от regime_cache)",
    )

    add_ma_argument(parser)
    args = parser.parse_args()
    handle_common_arguments(
        args,
        parser,
        "swing_check",
        context={"strategies": ", ".join(STRATEGIES)},
    )

    period = "2y"

    if args.tickers and not args.strategy:
        parser.error(tr("Параметърът --strategy е задължителен при използване на --tickers!", "--strategy is required when using --tickers!"))

    is_live_bar = (args.bars_back == 0 and args.as_of is None) 
    
    active_cfg = STRATEGIES[args.strategy] if args.strategy else None
    
    min_regime = active_cfg.get("min_regime") if active_cfg else None
    if min_regime is not None and is_live_bar:
        if args.regime is not None:
            regime_score = int(args.regime)
        else:
            cached_regime = JournalRegimeCacheBackend().load(today_iso())
            if cached_regime is None:
                print(
                    f"{YELLOW}[!] {tr('Липсва актуален днешен запис за пазарния режим в базата — пусни market_regime.py или подай --regime N.', 'Missing today market regime in database — run market_regime.py or pass --regime N.')}{RESET}"
                )
                sys.exit(1)
            regime_score = cached_regime.score

        if regime_score < int(min_regime):
            print(
                f"{YELLOW}[!] {tr(f'Пазарният режим е {regime_score}/5, а стратегията {args.strategy} изисква поне {int(min_regime)}/5.', f'Market regime is {regime_score}/5, while strategy {args.strategy} requires at least {int(min_regime)}/5.')}{RESET}"
            )
            sys.exit(0)

    low_vol_tickers = []

    if args.tickers:
        tickers = list(dict.fromkeys(t.upper() for t in args.tickers))
        data = yf.download(
            tickers=tickers,
            period=period,
            progress=False,
            group_by="ticker",
            threads=False,
        )
        base_matches = []
        handle_matches = []
        combined_matches = []
        results = []
        rejected = []
        unavailable = []

        for ticker in tickers:
            raw_t = _extract_ticker_df(data, ticker, single_mode=(len(tickers) == 1))
            if raw_t.empty:
                unavailable.append({
                    "ticker": ticker,
                    "reason": tr("Няма данни за този тикер от доставчика", "No data for this ticker from the data provider"),
                })
                continue

            ticker_data = slice_history(raw_t, args.as_of, args.bars_back)

            is_base, is_handle, reject_reason = classify_swing_candidate(
                ticker_data,
                risk_usd=args.risk,
                cfg=active_cfg,
                ma_mode=args.ma,
                max_pos_usd=args.max_pos,
            )

            if is_base:
                base_matches.append(ticker)
            if is_handle:
                handle_matches.append(ticker)
            if is_base or is_handle:
                combined_matches.append(ticker)
            else:
                rejected.append({
                    "ticker": ticker,
                    "reason": reject_reason or tr("Не покрива критериите на стратегията", "Does not meet the strategy criteria"),
                })

            if is_base or is_handle or args.all:
                res = evaluate_swing_candidate(
                    ticker,
                    df=ticker_data,
                    risk_usd=args.risk,
                    ma_mode=args.ma,
                    cfg=active_cfg,
                    max_pos_usd=args.max_pos,
                )
                if res and "error" not in res:
                    res["is_match"] = is_base or is_handle
                    res["reject_reason"] = "" if is_base or is_handle else reject_reason or ""
                    if res["rel_vol"] < 0.35:
                        low_vol_tickers.append(ticker)
                    results.append(res)
                else:
                    unavailable.append({
                        "ticker": ticker,
                        "reason": reject_reason or tr("Недостатъчно данни за изчисляване на метриките", "Insufficient data to calculate screening metrics"),
                    })

        results.sort(key=lambda r: not r.get("is_match", False))
        print(f"\n{tr('База (10д) списък', 'Base (10d) list')}     : {' '.join(base_matches) if base_matches else tr('няма', 'none')}")
        print(f"{tr('Дръжка/Моментум списък', 'Handle/Momentum list')}: {' '.join(handle_matches) if handle_matches else tr('няма', 'none')}")
        print(f"{tr('Комбиниран', 'Combined')}            : {' '.join(combined_matches) if combined_matches else tr('няма', 'none')}")
        print_candidates_table(results, args.strategy, args.risk, include_reason=args.all)

        if args.details:
            for r in results:
                if r.get("is_match"):
                    print_single_report(r,is_live_bar)

        if args.all:
            print_rejections_table(
                unavailable,
                tr("ТИКЕРИ БЕЗ ДАННИ ЗА ОСНОВНАТА ТАБЛИЦА", "TICKERS WITHOUT DATA FOR THE MAIN TABLE"),
            )
        else:
            print_rejections_table(
                rejected + unavailable,
                tr("ОТХВЪРЛЕНИ / НЕОЦЕНЕНИ КАНДИДАТИ", "REJECTED / UNEVALUATED CANDIDATES"),
            )
    else:
        detail_tickers = list(dict.fromkeys(t.upper() for t in (args.ticker or ["WMT"])))
        raw_df = yf.download(
            tickers=detail_tickers,
            period=period,
            progress=False,
            group_by="ticker",
            threads=False,
        )
        for ticker in detail_tickers:
            t_df = _extract_ticker_df(raw_df, ticker, single_mode=(len(detail_tickers) == 1))
            clean_df = slice_history(t_df, args.as_of, args.bars_back)
            res = evaluate_swing_candidate(
                ticker,
                df=clean_df,
                risk_usd=args.risk,
                ma_mode=args.ma,
                cfg=None,
                max_pos_usd=args.max_pos,
            )
            if res:
                if "error" not in res and res["rel_vol"] < 0.35 and (args.bars_back == 0 and args.as_of is None):
                    low_vol_tickers.append(ticker)
                print_single_report(res, is_live_bar)

    if low_vol_tickers and args.bars_back == 0 and args.as_of is None and args.tickers:
        tickers_str = ", ".join(low_vol_tickers)
        print(
            f"\n{YELLOW}[!] {tr('Забележка: Нисък относителен обем (< 0.35x) за:', 'Note: Low relative volume (< 0.35x) for:')} {tickers_str} — {tr('вероятно незатворена сесия (пробвай --bars-back 1).', 'likely an open session (try --bars-back 1).')}{RESET}"
        )
