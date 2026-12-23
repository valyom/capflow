
import re

GREEN  = "\033[92m"
YELLOW = "\033[93m"
RED    = "\033[91m"
CYAN   = "\033[96m"
BOLD   = "\033[1m"
RESET  = "\033[0m"

ANSI_RE = re.compile(r"\033\[[0-9;]*m")

def pad_ansi(text: str, width: int, align: str = "<") -> str:
    visible_len = len(ANSI_RE.sub("", text))
    pad = max(width - visible_len, 0)
    return f"{text}{' ' * pad}" if align == "<" else f"{' ' * pad}{text}"

def print_swing_check_legend() -> None:
    print(f"\n{BOLD}=== {tr('ЛЕГЕНДА НА ТАБЛИЧНИТЕ БАДЖОВЕ (SWING СКРИЙНИНГ)', 'TABLE BADGES LEGEND (SWING SCREENING)')} ==={RESET}")
    items = [
        ("ATR% (СВИВ)", tr("Дневен ATR(14) в % от цената и отношение ATR5/ATR14 (<0.95x = свиване на волатилността).",
                           "Daily ATR(14) as % of price and ATR5/ATR14 ratio (<0.95x = volatility contraction).")),
        ("БАР (ОБЕМ)", tr("Тяло на последната свещ (зелено = ръст, червено = спад) и относителен обем спрямо 20д средно.",
                          "Last candle body % (green = up, red = down) and relative volume vs 20d average.")),
        (f"{GREEN}СИЛЕН ТРЕНД{RESET}", tr("Цената е над MA20 > MA50 > MA200 и не е прегряла (<= +9% над MA20).",
                                        "Price is above aligned MA20 > MA50 > MA200 and not overextended (<= +9% vs MA20).")),
        (f"{YELLOW}РАНЕН / РЕЙНДЖ{RESET}", tr("Над пълзящите средни, но MA50 все още е под MA200.",
                                             "Above moving averages, but MA50 is still below MA200.")),
        (f"{YELLOW}ПРЕГРЯЛА +X%{RESET}", tr("Твърде далеч над MA20 (> +9%) — висок риск от краткосрочно отдръпване.",
                                            "Too far extended above MA20 (> +9%) — high risk of short-term pullback.")),
        (f"{GREEN}НОВ 6М ВРЪХ{RESET} / {GREEN}+X.XXR чист{RESET}", tr("Няма стар 6-месечен връх или е на >= 1.5R над входа (свободен път до TP1).",
                                                                     "New 6M breakout or >= 1.5R room to 6M high (clear path to TP1).")),
        (f"{YELLOW}+X.XXR <1.5{RESET}", tr("Стар 6-месечен връх на по-малко от 1.5R над входа (възможна съпротива).",
                                          "Overhead 6M high less than 1.5R above entry (potential resistance).")),
        (f"{GREEN}ПРОБИВ! (+X%){RESET}", tr("Активен пробив над тавана на базата (до +4%) със силен зелен бар.",
                                           "Active breakout above base ceiling (up to +4%) with a strong green candle.")),
        (f"{CYAN}БАЗА 10д (X%){RESET}", tr("Стегната 10/15-дневна консолидация с обща височина (Max-Min)/Min = X%.",
                                         "Tight 10/15-day consolidation with total height (Max-Min)/Min = X%.")),
        (f"{YELLOW}СЛАБ ПРОБИВ{RESET} / {YELLOW}КЪСЕН{RESET}", tr("Пробив с малко тяло/сянка или вече избягал > +4% над тавана.",
                                                                 "Weak candle breakout or already extended > +4% above ceiling.")),
    ]
    for badge, desc in items:
        print(f"  {pad_ansi(badge, 24)} : {desc}")


    print(f"  {CYAN}--regime N{RESET}         : {tr('Ръчно задава пазарния режим (0..5) при стратегии с min_regime; иначе чете днешния запис от базата', 'Manually overrides market regime (0..5) for strategies with min_regime; otherwise reads today entry from DB')}")
