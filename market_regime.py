import numpy as np
import sys
import argparse
from i18n import configure_from_argv, tr
from portfolio_data import (
    load_portfolio_positions,
    market_values_from_close_prices,
    yahoo_symbol,
)
from trade_store import DEFAULT_DATABASE_PATH
from indicators import add_ma_argument, compute_close_indicators, ma_labels
from prices import fetch_close_history
from regime_cache import JournalRegimeCacheBackend, today_iso
from help_prints import (
    GREEN,
    YELLOW,
    RED,
    BOLD,
    RESET,
    add_common_arguments,
    handle_common_arguments,
)


MA_FAST   = 20
MA_MEDIUM = 50
MA_SLOW   = 200


# === КОНФИГУРАЦИЯ И ПРАГОВЕ НА ПАЗАРНИЯ РЕЖИМ ===
VIX_CALM_MAX        = 18.0   # Под 18: пълно спокойствие (зелен цвят на VIX)
VIX_SCORE_BONUS_MAX = 20.0   # Под 20: носи +1 бонус точка в score
VIX_PANIC_MIN       = 27.0   # Над или равно на 27: директна ЧЕРВЕНА светлина

SCORE_GREEN_MIN  = 4         # Минимум 4 от 5 точки за ЗЕЛЕНА светлина
SCORE_PTS_EMA50  = 2         # Точки при RSP > MA50
SCORE_PTS_EMA20  = 1         # Точки при RSP > MA20
SCORE_PTS_IWM50  = 1         # Бонус точка при IWM (малки компании) > MA50
SCORE_PTS_VIX    = 1         # Бонус точка при спокоен VIX (< 20)
VIX_SPIKE_MAX    = 0.12      # Над +12% дневен скок на VIX блокира зелената светлина

# === КОНСТАНТИ ЗА ВАЛУТЕН И ЛИХВЕН РИСК ===
TRADING_DAYS_YEAR  = 252
TRADING_DAYS_MONTH = 22

RATE_DIFF_GREEN_BPS  = 10.0  # До +10 bps месечна промяна в лихвите е зелено
RATE_DIFF_YELLOW_BPS = 30.0  # До +30 bps е жълто, над 30 bps е червено
RATE_CORR_WARN_LIMIT = -0.15 # Праг на отрицателна корелация за уязвимост към лихви

# Приблизителна USD експозиция по фондове (~70% в EUNL и ~85% в SMH)
USD_EXPOSURE_FRACTIONS = {
    "EUNL": 0.70,
    "SMH":  0.85,
    "XDWH": 0.72,
    "XDWS": 0.62,
    "IS3N": 0.25,
}


def check_currency_and_rate_risk(period="1y", database_path=DEFAULT_DATABASE_PATH, ma_mode="ema"):
    positions = load_portfolio_positions(database_path)
    port_tickers = list(dict.fromkeys(yahoo_symbol(position) for position in positions))
    macro_tickers = ["EURUSD=X", "^TNX"]
    all_tickers = port_tickers + macro_tickers

    data = fetch_close_history(all_tickers, period=period, interval="1d", auto_adjust=True, ffill=True).dropna()
    if data.empty:
        raise RuntimeError(tr("Yahoo Finance не върна цени на затваряне за портфейла и макро данните", "Yahoo Finance returned no closing prices for the portfolio and macro data"))
    
    holdings_eur = market_values_from_close_prices(positions, data)
    returns = data.pct_change().dropna()

    # Изчисляване на доходността на портфейла
    total_val = sum(holdings_eur.values())
    weights = np.array([holdings_eur[t] / total_val for t in port_tickers])
    port_ret = returns[port_tickers].dot(weights)

    # 1. ВАЛУТЕН РИСК (EUR/USD)
    eurusd = data["EURUSD=X"]
    fx_curr = float(eurusd.iloc[-1])
    fx_ind = compute_close_indicators(eurusd, ma_mode=ma_mode)
    if fx_ind is None:
        raise RuntimeError(tr("Недостатъчно данни за индикаторите на EUR/USD", "Insufficient EUR/USD indicator data"))
    fx_ma50 = fx_ind.ma50
    fx_vol = float(returns["EURUSD=X"].std() * np.sqrt(TRADING_DAYS_YEAR))
    fx_corr = float(port_ret.corr(returns["EURUSD=X"]))

    usd_exposure_eur = sum(
        value * USD_EXPOSURE_FRACTIONS.get(symbol.split(".", 1)[0], 0.0)
        for symbol, value in holdings_eur.items()
    )
    usd_weight = usd_exposure_eur / total_val

    if fx_curr < fx_ma50:
        fx_trend = tr("Скъп долар (Плюс за старите USD позиции | Купувай нови EUR активи)", "Strong dollar (positive for existing USD positions | buy new EUR assets)")
        fx_color = YELLOW
    else:
        fx_trend = tr("Евтин долар (Изгодно за нови покупки в USD | EUNL, SMH, US акции)", "Weak dollar (favorable for new USD purchases | EUNL, SMH, US stocks)")
        fx_color = GREEN

    # 2. ЛИХВЕН РИСК (US 10-Year Treasury Yield ^TNX)
    tnx = data["^TNX"]
    rate_curr = float(tnx.iloc[-1])
    rate_1m_ago = float(tnx.iloc[-TRADING_DAYS_MONTH]) if len(tnx) > TRADING_DAYS_MONTH else float(tnx.iloc[0])
    rate_diff_bps = (rate_curr - rate_1m_ago) * 100
    rate_corr = float(port_ret.corr(returns["^TNX"]))

    rate_color = (
        GREEN if rate_diff_bps <= RATE_DIFF_GREEN_BPS
        else (YELLOW if rate_diff_bps <= RATE_DIFF_YELLOW_BPS else RED)
    )

    print(f"\n{BOLD}=== {tr('ВАЛУТЕН И ЛИХВЕН РИСК', 'CURRENCY AND INTEREST RATE RISK')} ({tr('База', 'Period')}: {period}) ==={RESET}")
    print(f"{tr('Валутен курс', 'Exchange rate')} EUR/USD   : {fx_curr:.4f} ({fx_ind.lbl50}: {fx_ma50:.4f}) -> {fx_color}{fx_trend}{RESET}")
    print(f"{tr('Валутна волатилност', 'FX volatility')}    : {fx_vol:.2%} | {tr('Корелация с портфейла', 'Portfolio correlation')}: {fx_corr:+.2f}")
    print(f"{tr('Реална USD експозиция', 'Effective USD exposure')}  : ~{usd_exposure_eur:,.0f} EUR ({usd_weight:.1%} {tr('от капитала', 'of capital')})")
    print("-" * 55)
    print(f"{tr('10г. лихва САЩ', 'US 10Y yield')} (US10Y) : {rate_curr:.2f}% ({tr('1м промяна', '1m change')}: {rate_color}{rate_diff_bps:+.0f} bps{RESET})")
    print(f"{tr('Чувствителност към лихви', 'Rate sensitivity')}: {rate_corr:+.2f} {tr('(Уязвим при ръст на лихвите)', '(Vulnerable to rising rates)') if rate_corr < RATE_CORR_WARN_LIMIT else tr('(Неутрален)', '(Neutral)')}")


def check_market_regime(ma_mode="ema"):
    lbl20, lbl50, lbl200 = ma_labels(ma_mode)
    tickers = ["RSP", "SPY", "IWM", "^VIX"]
    raw = fetch_close_history(tickers, period="1y", interval="1d", auto_adjust=True, ffill=False)

    rsp = raw["RSP"].dropna()
    spy = raw["SPY"].dropna()
    iwm = raw["IWM"].dropna()
    vix = raw["^VIX"].dropna()

    rsp_curr = float(rsp.iloc[-1])
    rsp_prev = float(rsp.iloc[-2])
    rsp_chg  = (rsp_curr / rsp_prev) - 1
    rsp_ind  = compute_close_indicators(rsp, ma_mode=ma_mode)
    if rsp_ind is None:
        raise RuntimeError(tr("Недостатъчно данни за индикаторите на RSP", "Insufficient RSP indicator data"))
    rsp_ma20, rsp_ma50, rsp_ma200 = rsp_ind.ma20, rsp_ind.ma50, rsp_ind.ma200

    spy_curr = float(spy.iloc[-1])
    spy_prev = float(spy.iloc[-2])
    spy_chg  = (spy_curr / spy_prev) - 1
    spy_ind  = compute_close_indicators(spy, ma_mode=ma_mode)
    if spy_ind is None:
        raise RuntimeError(tr("Недостатъчно данни за индикаторите на SPY", "Insufficient SPY indicator data"))
    spy_ma50 = spy_ind.ma50

    iwm_curr = float(iwm.iloc[-1])
    iwm_prev = float(iwm.iloc[-2])
    iwm_chg  = (iwm_curr / iwm_prev) - 1
    iwm_ind  = compute_close_indicators(iwm, ma_mode=ma_mode)
    if iwm_ind is None:
        raise RuntimeError(tr("Недостатъчно данни за индикаторите на IWM", "Insufficient IWM indicator data"))
    iwm_ma50 = iwm_ind.ma50

    vix_curr = float(vix.iloc[-1])
    vix_prev = float(vix.iloc[-2])
    vix_chg  = (vix_curr / vix_prev) - 1 if vix_prev > 0 else 0.0

    # Точкуване на база RSP + IWM + VIX (макс. 5 т.)
    score = 0
    if rsp_curr > rsp_ma50:
        score += SCORE_PTS_EMA50
    if rsp_curr > rsp_ma20:
        score += SCORE_PTS_EMA20
    if iwm_curr > iwm_ma50:
        score += SCORE_PTS_IWM50
    if vix_curr < VIX_SCORE_BONUS_MAX:
        score += SCORE_PTS_VIX

    JournalRegimeCacheBackend().save(today_iso(), int(score))
    rsp_aligned = (rsp_ma20 > rsp_ma50) and (rsp_ma50 > rsp_ma200)
    vix_spiking = vix_chg > VIX_SPIKE_MAX

    if rsp_curr < rsp_ma200 or vix_curr >= VIX_PANIC_MIN or score == 0:
        light = f"{RED}{tr('ЧЕРВЕНА СВЕТЛИНА (Защитен режим)', 'RED LIGHT (Defensive mode)')}{RESET}"
        advice = tr(
            "Не отваряй нови дълги суинг позиции. Защитният режим е задействан от поне едно условие: RSP под MA200, VIX поне 27 или оценка 0.",
            "Do not open new long swing positions. Defensive mode is triggered by at least one condition: RSP below MA200, VIX at least 27, or a score of 0.",
        )
    elif score >= SCORE_GREEN_MIN and rsp_aligned and not vix_spiking:
        light = f"{GREEN}{tr('ЗЕЛЕНА СВЕТЛИНА (Широк бичи тренд)', 'GREEN LIGHT (Broad bullish trend)')}{RESET}"
        advice = tr("Пълна газ за суинг сделки! Вторият ешалон (RSP + IWM) е в силен възход.", "Favorable conditions for swing trades. The broad market (RSP + IWM) is in a strong uptrend.")
    elif score >= SCORE_GREEN_MIN:
        reasons = []
        if vix_spiking:
            reasons.append(tr("дневният скок на VIX е над 12%", "daily VIX jump is above 12%"))
        if not rsp_aligned:
            if rsp_ma20 <= rsp_ma50:
                reasons.append(tr(f"{lbl20} не е над {lbl50}", f"{lbl20} is not above {lbl50}"))
            if rsp_ma50 <= rsp_ma200:
                reasons.append(tr(f"{lbl50} не е над {lbl200}", f"{lbl50} is not above {lbl200}"))
        reason = "; ".join(reasons)
        light = f"{YELLOW}{tr('ЖЪЛТА СВЕТЛИНА (Възстановяване / Внимание', 'YELLOW LIGHT (Recovery / Caution')} — {reason}){RESET}"
        advice = tr("Умерен режим: влизай селективно (до 50% обем) в най-силните пробиви.", "Moderate regime: enter selectively (up to 50% size) in strongest breakouts.")
    else:
        light = f"{YELLOW}{tr('ЖЪЛТА СВЕТЛИНА (Смесен / Селективен пазар)', 'YELLOW LIGHT (Mixed / selective market)')}{RESET}"
        advice = tr("Повишено внимание! Намали обемите наполовина и дръж макс. 1-2 позиции.", "Use caution. Halve position sizes and hold at most 1–2 positions.")

    print(f"\n{BOLD}=== {tr('СВЕТОФАР НА ШИРОКИЯ ПАЗАР', 'BROAD MARKET TRAFFIC LIGHT')} (SWING FILTER: RSP + IWM vs SPY | {score}/5) ==={RESET}")
    print(f"{tr('Статус', 'Status')} : {BOLD}{light}{RESET}")
    print(f"{tr('Правило', 'Guidance')}: {advice}\n")

    print(f"RSP (Equal Weight) : {rsp_curr:>7.2f} $ ({rsp_chg:+.2%})  <-- {tr('Главен барометър за суинг', 'Main swing barometer')}")
    print(f"  - vs {lbl20:<6}     : {(rsp_curr/rsp_ma20 - 1):>+7.2%} ({tr('Над', 'Above') if rsp_curr > rsp_ma20 else tr('Под', 'Below')} {rsp_ma20:.2f} $)")
    print(f"  - vs {lbl50:<6}     : {(rsp_curr/rsp_ma50 - 1):>+7.2%} ({tr('Над', 'Above') if rsp_curr > rsp_ma50 else tr('Под', 'Below')} {rsp_ma50:.2f} $)")
    print(f"  - vs {lbl200:<6}    : {(rsp_curr/rsp_ma200 - 1):>+7.2%} ({tr('Над', 'Above') if rsp_curr > rsp_ma200 else tr('Под', 'Below')} {rsp_ma200:.2f} $)")

    print(f"\nIWM (Russell 2000) : {iwm_curr:>7.2f} $ ({iwm_chg:+.2%}) | vs {lbl50}: {(iwm_curr/iwm_ma50 - 1):>+7.2%}")
    print(f"SPY (Cap-Weighted) : {spy_curr:>7.2f} $ ({spy_chg:+.2%}) | vs {lbl50}: {(spy_curr/spy_ma50 - 1):>+7.2%}")

    common_idx = rsp.index.intersection(spy.index)
    ratio = rsp.loc[common_idx] / spy.loc[common_idx]
    ratio_curr = float(ratio.iloc[-1])
    ratio_ind  = compute_close_indicators(ratio, ma_mode=ma_mode)
    if ratio_ind is None:
        raise RuntimeError(tr("Недостатъчно данни за индикаторите RSP/SPY", "Insufficient RSP/SPY indicator data"))
    ratio_ma20, ratio_ma50 = ratio_ind.ma20, ratio_ind.ma50

    rot_20 = (ratio_curr / ratio_ma20) - 1
    rot_50 = (ratio_curr / ratio_ma50) - 1

    if ratio_curr > ratio_ma20 and ratio_curr > ratio_ma50:
        rot_msg = f"{GREEN}{tr('РОТАЦИЯ КЪМ ВТОРИЯ ЕШАЛОН (Масовите акции бият гигантите)', 'ROTATION INTO BROAD MARKET (Equal weight outperforms mega caps)')}{RESET}"
    elif ratio_curr > ratio_ma50:
        rot_msg = f"{YELLOW}{tr('УМЕРЕНА РОТАЦИЯ (Дългосрочно предимство за широкия пазар)', 'MODERATE ROTATION (Long-term advantage for the broad market)')}{RESET}"
    else:
        rot_msg = f"{RED}{tr('ДОМИНАЦИЯ НА ГИГАНТИТЕ (Капиталът стои в мега-капитализациите)', 'MEGA CAPS DOMINATE (Capital remains in mega caps)')}{RESET}"

    print(f"{tr('Ротация', 'Rotation')} (RSP/SPY) : {ratio_curr:.4f} (vs {lbl20}: {rot_20:+.2%}, vs {lbl50}: {rot_50:+.2%}) -> {rot_msg}")

    vix_color = GREEN if vix_curr < VIX_CALM_MAX else (YELLOW if vix_curr < VIX_PANIC_MIN else RED)
    print(f"VIX ({tr('Страх', 'Fear')})        : {vix_color}{vix_curr:>7.2f}{RESET} ({tr('днес', 'today')}: {vix_chg:+.1%}, {tr('вчера', 'yesterday')}: {vix_prev:.2f})")

def main(ma_mode="ema"):
    check_market_regime(ma_mode=ma_mode)
    check_currency_and_rate_risk(period="1y", ma_mode=ma_mode)


if __name__ == "__main__":
    configure_from_argv(sys.argv)
    parser = argparse.ArgumentParser(description="Market regime and macro risk")
    add_ma_argument(parser)
    add_common_arguments(parser)
    args = parser.parse_args()
    lbl20, lbl50, lbl200 = ma_labels(args.ma)
    handle_common_arguments(
        args,
        parser,
        "market_regime",
        context={"ma20_label": lbl20, "ma50_label": lbl50, "ma200_label": lbl200},
    )
    main(ma_mode=args.ma)
