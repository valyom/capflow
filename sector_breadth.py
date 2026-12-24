from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass

from help_prints import (
    GREEN,
    YELLOW,
    RED,
    CYAN,
    BOLD,
    RESET,
    add_common_arguments,
    handle_common_arguments,
    pad_ansi,
)
from i18n import configure_from_argv, tr
from indicators import MAMode, add_ma_argument, compute_equal_weight_breadth
from prices import fetch_close_history


EQUAL_WEIGHT_PAIRS: list[tuple[str, str, str]] = [
    ("RSP", "SPY", "S&P 500: равно претеглен (RSP) vs гиганти (SPY)"),
    ("QQQE", "QQQ", "Nasdaq-100: равно претеглен (QQQE) vs гиганти (QQQ)"),
    ("RSPC", "XLC", "Комуникации: равно претеглен (RSPC) vs гиганти (XLC)"),
    ("RSPT", "XLK", "Технологии: равно претеглен (RSPT) vs гиганти (XLK)"),
    ("RSPD", "XLY", "Циклични: равно претеглен (RSPD) vs гиганти (XLY)"),
    ("RSPH", "XLV", "Здравеопазване: равно претеглен (RSPH) vs гиганти (XLV -> XDWH)"),
    ("RSPS", "XLP", "Основни стоки: равно претеглен (RSPS) vs гиганти (XLP -> XDWS)"),
]

EQUAL_WEIGHT_LABELS_EN = {
    ("RSP", "SPY"): "S&P 500: equal-weight (RSP) vs mega caps (SPY)",
    ("QQQE", "QQQ"): "Nasdaq-100: equal-weight (QQQE) vs mega caps (QQQ)",
    ("RSPC", "XLC"): "Communications: equal-weight (RSPC) vs mega caps (XLC)",
    ("RSPT", "XLK"): "Technology: equal-weight (RSPT) vs mega caps (XLK)",
    ("RSPD", "XLY"): "Consumer discretionary: equal-weight (RSPD) vs mega caps (XLY)",
    ("RSPH", "XLV"): "Healthcare: equal-weight (RSPH) vs mega caps (XLV -> XDWH)",
    ("RSPS", "XLP"): "Consumer staples: equal-weight (RSPS) vs mega caps (XLP -> XDWS)",
}

NEUTRAL_BAND_PCT = 0.20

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

        if metrics.eq_above_ma20 and metrics.ratio_vs_ma20_pct > NEUTRAL_BAND_PCT:
            status = tr(f"широко ({eq})", f"broad participation ({eq})")
            status_color = GREEN
        elif not metrics.eq_above_ma20 and metrics.ratio_vs_ma20_pct < -NEUTRAL_BAND_PCT:
            status = tr(f"само гиганти ({cap})", f"mega caps only ({cap})")
            status_color = YELLOW
        else:
            status = tr("баланс", "balanced")
            status_color = CYAN

        rows.append(
            SectorBreadthRow(
                signature=f"{eq} vs {cap}",
                status=status,
                status_color=status_color,
                day_diff_pct=metrics.day_diff_pct,
                ratio_vs_ma20_pct=metrics.ratio_vs_ma20_pct,
                ma20_label=metrics.ma20_label,
                label=tr(label, EQUAL_WEIGHT_LABELS_EN.get((eq, cap), label)),
            )
        )
    return rows


def _fmt_diff_pct(val: float) -> str:
    col = GREEN if val > NEUTRAL_BAND_PCT else (RED if val < -NEUTRAL_BAND_PCT else YELLOW)
    return f"{col}{val:>+6.2f}%{RESET}"


def print_sector_breadth(rows: list[SectorBreadthRow], ma_mode: MAMode = "ema") -> None:
    ma_lbl = rows[0].ma20_label if rows else ("SMA20" if ma_mode == "sma" else "EMA20")
    print(f"\n{BOLD}=== {tr('ШИРИНА В КОНЦЕНТРИРАНИТЕ СЕКТОРИ (EQUAL vs CAP WEIGHT)', 'BREADTH IN CONCENTRATED SECTORS (EQUAL vs CAP WEIGHT)')} ==={RESET}")
    hdr = (
        f"{pad_ansi(tr('СИГНАТУРА', 'SIGNATURE'), 15)} "
        f"{pad_ansi(tr('СТАТУС', 'STATUS'), 22)} "
        f"{pad_ansi(tr('ДНЕС', 'TODAY'), 8, '>')} "
        f"{pad_ansi(f'vs {ma_lbl}', 9, '>')} "
        f"{tr('СРАВНЕНИЕ', 'COMPARISON')}"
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
    configure_from_argv(sys.argv)
    parser = argparse.ArgumentParser(
        description=tr("Ширина на пазара: equal-weight спрямо cap-weight", "Equal-weight vs cap-weight sector breadth")
    )
    add_ma_argument(parser, default="ema")
    parser.add_argument(
        "-p",
        "--period",
        default="6mo",
        help=tr("Период на историята (по подразбиране: 6mo)", "History period (default: 6mo)"),
    )
    add_common_arguments(parser)
    args = parser.parse_args()
    handle_common_arguments(args, parser, "sector_breadth")
    rows = fetch_sector_breadth(period=args.period, ma_mode=args.ma)
    print_sector_breadth(rows, ma_mode=args.ma)
