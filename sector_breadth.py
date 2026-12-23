from __future__ import annotations

import argparse
from dataclasses import dataclass

from help_prints import pad_ansi
from indicators import MAMode, add_ma_argument, compute_equal_weight_breadth
from prices import fetch_close_history

GREEN  = "\033[92m"
YELLOW = "\033[93m"
RED    = "\033[91m"
CYAN   = "\033[96m"
BOLD   = "\033[1m"
RESET  = "\033[0m"

EQUAL_WEIGHT_PAIRS: list[tuple[str, str, str]] = [
    ("RSP", "SPY", "S&P 500: равно претеглен (RSP) vs гиганти (SPY)"),
    ("QQQE", "QQQ", "Nasdaq-100: равно претеглен (QQQE) vs гиганти (QQQ)"),
    ("RSPC", "XLC", "Комуникации: равно претеглен (RSPC) vs гиганти (XLC)"),
    ("RSPT", "XLK", "Технологии: равно претеглен (RSPT) vs гиганти (XLK)"),
    ("RSPD", "XLY", "Циклични: равно претеглен (RSPD) vs гиганти (XLY)"),
    ("RSPH", "XLV", "Здравеопазване: равно претеглен (RSPH) vs гиганти (XLV -> XDWH)"),
    ("RSPS", "XLP", "Основни стоки: равно претеглен (RSPS) vs гиганти (XLP -> XDWS)"),
]


@dataclass(frozen=True)
class SectorBreadthRow:
    signature: str
    status: str
    status_color: str
    day_diff_pct: float
    ratio_vs_ma20_pct: float
    ma20_label: str
    label: str


def fetch_sector_breadth(
    pairs: list[tuple[str, str, str]] = EQUAL_WEIGHT_PAIRS,
    period: str = "6mo",
    ma_mode: MAMode = "ema",
    span: int = 20,
) -> list[SectorBreadthRow]:
    tickers = sorted({sym for eq, cap, _ in pairs for sym in (eq, cap)})
    raw = fetch_close_history(
        tickers,
        period=period,
        interval="1d",
        auto_adjust=True,
        ffill=False,
    )
    if raw.empty:
        return []

    rows: list[SectorBreadthRow] = []
    for eq, cap, label in pairs:
        if eq not in raw.columns or cap not in raw.columns:
            continue
        metrics = compute_equal_weight_breadth(
            raw[eq],
            raw[cap],
            ma_mode=ma_mode,
            span=span,
        )
        if metrics is None:
            continue

        if metrics.eq_above_ma20 and metrics.ratio_vs_ma20_pct >= 0.0:
            status = f"широко ({eq})"
            status_color = GREEN
        elif not metrics.eq_above_ma20 and metrics.ratio_vs_ma20_pct < 0.0:
            status = f"само гиганти ({cap})"
            status_color = YELLOW
        else:
            status = "баланс"
            status_color = CYAN

        rows.append(
            SectorBreadthRow(
                signature=f"{eq} vs {cap}",
                status=status,
                status_color=status_color,
                day_diff_pct=metrics.day_diff_pct,
                ratio_vs_ma20_pct=metrics.ratio_vs_ma20_pct,
                ma20_label=metrics.ma20_label,
                label=label,
            )
        )
    return rows


def _fmt_diff_pct(val: float) -> str:
    col = GREEN if val > 0.2 else (RED if val < -0.2 else YELLOW)
    return f"{col}{val:>+6.2f}%{RESET}"


def print_sector_breadth(rows: list[SectorBreadthRow]) -> None:
    ma_lbl = rows[0].ma20_label if rows else "EMA20"
    print(f"\n{BOLD}=== ШИРИНА В КОНЦЕНТРИРАНИТЕ СЕКТОРИ (EQUAL vs CAP WEIGHT) ==={RESET}")
    hdr = (
        f"{pad_ansi('СИГНАТУРА', 15)} "
        f"{pad_ansi('СТАТУС', 22)} "
        f"{pad_ansi('ДНЕС', 8, '>')} "
        f"{pad_ansi(f'vs {ma_lbl}', 9, '>')} "
        f"СРАВНЕНИЕ"
    )
    print(BOLD + hdr + RESET)
    print("-" * 122)
    for r in rows:
        status_txt = f"{r.status_color}{r.status}{RESET}"
        print(
            f"{pad_ansi(r.signature, 15)} "
            f"{pad_ansi(status_txt, 22)} "
            f"{pad_ansi(_fmt_diff_pct(r.day_diff_pct), 8, '>')} "
            f"{pad_ansi(_fmt_diff_pct(r.ratio_vs_ma20_pct), 9, '>')} "
            f"{r.label}"
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Equal-weight vs cap-weight sector breadth")
    add_ma_argument(parser, default="ema")
    parser.add_argument("-p", "--period", default="6mo", help="History period (default: 6mo)")
    args = parser.parse_args()
    print_sector_breadth(fetch_sector_breadth(period=args.period, ma_mode=args.ma))
