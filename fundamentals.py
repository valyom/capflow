from __future__ import annotations

from abc import ABC, abstractmethod
import argparse
import asyncio
import datetime
import sys
from typing import Callable, Sequence

from event_cache import RequestRateLimiter
from help_prints import BOLD, CYAN, GREEN, RED, RESET, YELLOW, pad_ansi
from i18n import configure_from_argv, tr
from journal_store import FundamentalSnapshotDTO, JournalStore
from prices import fetch_live_prices, fetch_symbol_fundamentals

EARNINGS_REFRESH_BUFFER_DAYS = 2
DEFAULT_TTL_DAYS = 30
DEFAULT_PRUNE_DAYS = 60


class FundamentalsCacheBackend(ABC):
    @abstractmethod
    def load(self, symbols: list[str]) -> dict[str, FundamentalSnapshotDTO]:
        """Връща кешираните фундаментални записи за подадените тикери."""

    @abstractmethod
    def save(self, items: list[FundamentalSnapshotDTO]) -> None:
        """Записва обновените фундаментални записи в хранилището."""

    @abstractmethod
    def prune(self, cutoff_date: str) -> int:
        """Изтрива записи с fetched_date < cutoff_date и връща броя им."""

    @abstractmethod
    def latest_earnings_dates(self, symbols: list[str], today_iso: str) -> dict[str, str]:
        """Връща последната известна Earnings Date (YYYY-MM-DD) от дневния календар."""


class JournalFundamentalsCacheBackend(FundamentalsCacheBackend):
    def __init__(self, store: JournalStore | None = None) -> None:
        self._store = store if store is not None else JournalStore()

    def load(self, symbols: list[str]) -> dict[str, FundamentalSnapshotDTO]:
        return self._store.load_fundamentals(symbols)

    def save(self, items: list[FundamentalSnapshotDTO]) -> None:
        self._store.save_fundamentals(items)

    def prune(self, cutoff_date: str) -> int:
        return self._store.prune_fundamentals_cache(cutoff_date)

    def latest_earnings_dates(self, symbols: list[str], today_iso: str) -> dict[str, str]:
        cached_cal = self._store.load_calendar_cache(today_iso, symbols)
        out: dict[str, str] = {}
        for sym, events in cached_cal.items():
            edates = [
                ev.event_date
                for ev in events
                if ev.label.strip().casefold() == "earnings date"
            ]
            if edates:
                out[sym] = max(edates)
        return out


def _is_snapshot_stale(
    snap: FundamentalSnapshotDTO,
    ref_date: datetime.date,
    calendar_earnings_date: str | None = None,
) -> bool:
    """Проверява дали записът е изтекъл по TTL или след преминал отчет (+2 дни буфер)."""
    try:
        if ref_date > datetime.date.fromisoformat(snap.expires_date):
            return True
        fetched = datetime.date.fromisoformat(snap.fetched_date)
    except ValueError:
        return True

    for raw_ed in (calendar_earnings_date, snap.last_earnings_date):
        if not raw_ed:
            continue
        try:
            ed = datetime.date.fromisoformat(raw_ed[:10])
        except ValueError:
            continue
        refresh_after = ed + datetime.timedelta(days=EARNINGS_REFRESH_BUFFER_DAYS)
        if fetched < refresh_after <= ref_date:
            return True
    return False


async def _fetch_one(
    symbol: str,
    semaphore: asyncio.Semaphore,
    limiter: RequestRateLimiter,
    fetcher: Callable[..., FundamentalSnapshotDTO],
    ttl_days: int,
    ref_date: datetime.date,
    retry_delay: float,
) -> FundamentalSnapshotDTO | None:
    for attempt in range(2):
        async with semaphore:
            await limiter.wait()
            try:
                return await asyncio.to_thread(
                    fetcher, symbol, ttl_days=ttl_days, today=ref_date
                )
            except Exception:
                if attempt == 0:
                    await asyncio.sleep(retry_delay)
    return None


async def _fetch_missing_async(
    symbols: list[str],
    fetcher: Callable[..., FundamentalSnapshotDTO],
    ttl_days: int,
    ref_date: datetime.date,
    max_concurrency: int,
    requests_per_second: float,
    retry_delay: float,
) -> list[FundamentalSnapshotDTO]:
    semaphore = asyncio.Semaphore(max_concurrency)
    limiter = RequestRateLimiter(requests_per_second)
    results = await asyncio.gather(
        *(
            _fetch_one(
                sym, semaphore, limiter, fetcher, ttl_days, ref_date, retry_delay
            )
            for sym in symbols
        )
    )
    return [item for item in results if item is not None]


def get_fundamentals(
    symbols: Sequence[str],
    backend: FundamentalsCacheBackend | None = None,
    fetcher: Callable[..., FundamentalSnapshotDTO] = fetch_symbol_fundamentals,
    force_refresh: bool = False,
    ttl_days: int = DEFAULT_TTL_DAYS,
    max_concurrency: int = 2,
    requests_per_second: float = 1.5,
    retry_delay: float = 1.5,
    today: datetime.date | None = None,
) -> dict[str, FundamentalSnapshotDTO]:
    """Връща {symbol: FundamentalSnapshotDTO}, използвайки кеша и асинхронно обновяване."""
    clean_symbols = list(dict.fromkeys(s.strip().upper() for s in symbols if s and s.strip()))
    if not clean_symbols:
        return {}

    ref_date = today or datetime.date.today()
    cache = backend if backend is not None else JournalFundamentalsCacheBackend()
    cached = {} if force_refresh else cache.load(clean_symbols)
    cal_earnings = cache.latest_earnings_dates(clean_symbols, ref_date.isoformat())

    missing_or_stale = [
        sym
        for sym in clean_symbols
        if force_refresh
        or sym not in cached
        or _is_snapshot_stale(cached[sym], ref_date, cal_earnings.get(sym))
    ]

    if missing_or_stale:
        fetched = asyncio.run(
            _fetch_missing_async(
                symbols=missing_or_stale,
                fetcher=fetcher,
                ttl_days=ttl_days,
                ref_date=ref_date,
                max_concurrency=max_concurrency,
                requests_per_second=requests_per_second,
                retry_delay=retry_delay,
            )
        )
        if fetched:
            cache.save(fetched)
            for item in fetched:
                cached[item.symbol] = item

    return {sym: cached[sym] for sym in clean_symbols if sym in cached}


def _color_band(
    val: float | None,
    good_cond: Callable[[float], bool],
    bad_cond: Callable[[float], bool],
    text: str,
) -> str:
    if val is None or text == "-":
        return text
    if good_cond(val):
        return f"{GREEN}{text}{RESET}"
    if bad_cond(val):
        return f"{RED}{text}{RESET}"
    return f"{YELLOW}{text}{RESET}"


def _short_industry(name: str, width: int = 16) -> str:
    if not name:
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


def print_fundamentals_table(
    symbols: list[str],
    snapshots: dict[str, FundamentalSnapshotDTO],
    live_prices: dict[str, float] | None = None,
) -> None:
    print(f"\n{BOLD}=== {tr('ФУНДАМЕНТАЛНА ОЦЕНКА (КЕШИРАНИ ОТЧЕТИ + АКТУАЛНА ЦЕНА)', 'FUNDAMENTAL SNAPSHOT (CACHED FILINGS + LIVE PRICE)')} ==={RESET}")
    cols = [
        (tr("ТИКЕР", "TICKER"), 6, "<"),
        (tr("ИНДУСТРИЯ", "INDUSTRY"), 16, "<"),
        (tr("ЦЕНА", "PRICE"), 8, ">"),
        ("P/E", 7, ">"),
        ("PEG", 6, ">"),
        ("ND/EB", 6, ">"),
        ("C/D", 5, ">"),
        ("INT", 6, ">"),
        ("REV%", 7, ">"),
        ("GM%", 6, ">"),
        ("OM%", 6, ">"),
        ("ROE%", 6, ">"),
        ("FCFY%", 6, ">"),
        ("SH%", 6, ">"),
        (tr("КЕШ", "CACHE"), 10, ">"),
    ]
    header = " | ".join(pad_ansi(lbl, w, al) for lbl, w, al in cols)
    sep = "-" * (sum(w for _, w, _ in cols) + 3 * (len(cols) - 1))
    print(sep)
    print(BOLD + header + RESET)
    print(sep)

    for sym in symbols:
        snap = snapshots.get(sym)
        if snap is None:
            print(f"{pad_ansi(sym, 6)} | {tr('няма данни', 'no data')}")
            continue

        ext_p = live_prices.get(sym) if live_prices else None
        eff_p = ext_p if (ext_p is not None and ext_p > 0) else snap.reference_price
        price_txt = f"{eff_p:8.2f}" if eff_p is not None else f"{'-':>8}"

        if snap.is_reit:
            p_ffo = snap.price_to_ffo(eff_p)
            pe_txt = _color_band(
                p_ffo,
                lambda v: v < 15.0,
                lambda v: v > 50.0,
                f"{p_ffo:.1f}F" if p_ffo is not None else "-",
            )
        else:
            t_pe = snap.trailing_pe(eff_p)
            f_pe = snap.forward_pe(eff_p)
            if (t_pe is None or t_pe > 100.0) and f_pe is not None:
                pe_txt = _color_band(
                    f_pe,
                    lambda v: v < 20.0,
                    lambda v: v > 45.0,
                    f"{f_pe:.1f}e",
                )
            else:
                pe_txt = _color_band(
                    t_pe,
                    lambda v: v < 20.0,
                    lambda v: v > 40.0,
                    f"{t_pe:.1f}" if t_pe is not None else "-",
                )

        peg_v = snap.peg(eff_p)
        peg_txt = _color_band(
            peg_v,
            lambda v: v <= 1.20,
            lambda v: v > 2.00,
            f"{peg_v:.2f}" if peg_v is not None else "-",
        )

        nd = snap.net_debt_to_ebitda
        nd_txt = _color_band(
            nd,
            lambda v: v < 2.0,
            lambda v: v > 4.0,
            f"{nd:.2f}x" if nd is not None else "-",
        )

        cd = snap.cash_to_debt
        cd_txt = _color_band(
            cd,
            lambda v: v >= 0.50,
            lambda v: v < 0.15,
            f"{cd:.2f}x" if cd is not None else "-",
        )

        ic = snap.interest_cov
        int_txt = _color_band(
            ic,
            lambda v: v >= 6.0,
            lambda v: v < 2.5,
            f"{ic:.1f}x" if ic is not None else "-",
        )

        rev = snap.rev_growth_pct
        rev_txt = _color_band(
            rev,
            lambda v: v >= 15.0,
            lambda v: v < 0.0,
            f"{rev:+.1f}%" if rev is not None else "-",
        )
        gm = snap.gross_margin_pct
        gm_txt = _color_band(
            gm,
            lambda v: v >= 55.0,
            lambda v: v < 25.0,
            f"{gm:.1f}%" if gm is not None else "-",
        )
        om = snap.operating_margin_pct
        om_txt = _color_band(
            om,
            lambda v: v >= 15.0,
            lambda v: v < 0.0,
            f"{om:.1f}%" if om is not None else "-",
        )
        roe = snap.roe_pct
        roe_txt = _color_band(
            roe,
            lambda v: v >= 15.0,
            lambda v: v < 5.0,
            f"{roe:.1f}%" if roe is not None else "-",
        )
        fcfy = snap.fcf_yield_pct(eff_p)
        fcfy_txt = _color_band(
            fcfy,
            lambda v: v >= 4.0,
            lambda v: v < 0.0,
            f"{fcfy:.1f}%" if fcfy is not None else "-",
        )
        sh = snap.short_float_pct
        sh_txt = _color_band(
            sh,
            lambda v: v < 5.0,
            lambda v: v > 15.0,
            f"{sh:.1f}%" if sh is not None else "-",
        )

        cells = [
        pad_ansi(f"{BOLD}{sym}{RESET}", 6),
        pad_ansi(_short_industry(snap.industry), 16),
        pad_ansi(price_txt, 8, ">"),
        pad_ansi(pe_txt, 7, ">"),
        pad_ansi(peg_txt, 6, ">"),
        pad_ansi(nd_txt, 6, ">"),
        pad_ansi(cd_txt, 5, ">"),
        pad_ansi(int_txt, 6, ">"),
        pad_ansi(rev_txt, 7, ">"),
        pad_ansi(gm_txt, 6, ">"),
        pad_ansi(om_txt, 6, ">"),
        pad_ansi(roe_txt, 6, ">"),
        pad_ansi(fcfy_txt, 6, ">"),
        pad_ansi(sh_txt, 6, ">"),
        pad_ansi(snap.fetched_date, 10, ">"),
        ]
        print(" | ".join(cells))
    print(sep)


def print_fundamentals_legend() -> None:
    print(f"\n{BOLD}=== {tr('ЛЕГЕНДА ЗА ФУНДАМЕНТАЛНИТЕ ПОКАЗАТЕЛИ И ПАРАМЕТРИ', 'FUNDAMENTALS LEGEND & CLI OPTIONS')} ==={RESET}")
    sep = "-" * 112
    print(sep)
    print(
        f"{BOLD}{pad_ansi(tr('КОЛОНА', 'COL'), 6)} | "
        f"{pad_ansi(tr('ПОКАЗАТЕЛ', 'METRIC'), 22)} | "
        f"{pad_ansi(f'{GREEN}{tr("СИЛНО", "STRONG")}{RESET}', 24)} | "
        f"{pad_ansi(f'{YELLOW}{tr("УМЕРЕНО", "MODERATE")}{RESET}', 24)} | "
        f"{RED}{tr('РИСК / ВНИМАНИЕ', 'RISK / CAUTION')}{RESET}"
    )
    print(sep)
    rows = [
        ("P/E", tr("Цена / Печалба (TTM)", "Price / Earnings (TTM)"), "< 20", "20 .. 40", "> 40"),
        ("P/Ee", tr("Forward P/E (суфикс e)", "Forward P/E (suffix e)"), "< 20e", "20e .. 45e", "> 45e"),
        ("P/E*", tr("REIT P/FFO (суфикс F)", "REIT P/FFO (suffix F)"), "< 15F", "15F .. 50F", "> 50F"),
        ("PEG", tr("P/E към ръст на EPS", "P/E to EPS growth"), "<= 1.20", "1.21 .. 2.00", "> 2.00"),
        ("ND/EB", tr("Нетен дълг / EBITDA", "Net Debt / EBITDA"), "< 2.0x", "2.0x .. 4.0x", "> 4.0x"),
        ("C/D", tr("Кеш / Общ дълг", "Cash / Total Debt"), ">= 0.50x", "0.15x .. 0.49x", "< 0.15x"),
        ("INT", tr("Лихвено покритие", "Interest Coverage"), ">= 6.0x", "2.5x .. 5.9x", "< 2.5x"),
        ("REV%", tr("Ръст приходи (YoY)", "Revenue Growth (YoY)"), ">= +15.0%", "0.0% .. +14.9%", "< 0.0%"),
        ("GM%", tr("Брутен марж", "Gross Margin"), ">= 55.0%", "25.0% .. 54.9%", "< 25.0%"),
        ("OM%", tr("Оперативен марж", "Operating Margin"), ">= 15.0%", "0.0% .. 14.9%", "< 0.0%"),
        ("ROE%", tr("Възвръщаемост капитал", "Return on Equity"), ">= 15.0%", "5.0% .. 14.9%", "< 5.0%"),
        ("FCFY%", tr("Свободен кеш / Паз. кап.", "FCF Yield"), ">= 4.0%", "0.0% .. 3.9%", "< 0.0%"),
        ("SH%", tr("Шорт интерес (% float)", "Short % of Float"), "< 5.0%", "5.0% .. 15.0%", "> 15.0%"),
    ]
    for col, name, good, mid, bad in rows:
        print(
            f"{pad_ansi(col, 6)} | {pad_ansi(name, 22)} | "
            f"{pad_ansi(f'{GREEN}{good}{RESET}', 24)} | "
            f"{pad_ansi(f'{YELLOW}{mid}{RESET}', 24)} | "
            f"{RED}{bad}{RESET}"
        )
        print(sep)

    print(f"{BOLD}{tr('CLI параметри', 'CLI Options')}:{RESET}")
    print(f"  {CYAN}--tickers T1 T2 ...{RESET} : {tr('Списък от тикери за оценка', 'List of tickers to evaluate')}")
    print(f"  {CYAN}--refresh{RESET}           : {tr('Принудително обновяване независимо от кеша и TTL', 'Force refresh bypassing cache and TTL')}")
    print(f"  {CYAN}--cached-price{RESET}      : {tr('Ползва reference_price от кеша без пакетна заявка за цени', 'Use cached reference_price without fetching live prices')}")
    print(f"  {CYAN}--cleanup [DAYS]{RESET}    : {tr('Изтрива записи по-стари от DAYS дни (по подразбиране 60)', 'Delete cache entries older than DAYS (default: 60)')}")
    print(f"  {CYAN}--legend{RESET}            : {tr('Показва тази справка и излиза', 'Displays this reference and exits')}")
    print(sep)


def main() -> None:
    configure_from_argv(sys.argv)
    parser = argparse.ArgumentParser(
        description=tr("Кеширана фундаментална оценка на акции", "Cached fundamental stock evaluator")
    )
    parser.add_argument("--tickers", nargs="+", default=[], metavar="TICKER")
    parser.add_argument("--refresh", action="store_true")
    parser.add_argument("--cached-price", action="store_true")
    parser.add_argument(
        "--cleanup",
        nargs="?",
        const=DEFAULT_PRUNE_DAYS,
        type=int,
        default=None,
        metavar="DAYS",
        )
    parser.add_argument("--legend", action="store_true")
    args = parser.parse_args()
    
    if args.legend:
        print_fundamentals_legend()
        if not args.tickers and args.cleanup is None:
            return
    
    if not args.tickers and args.cleanup is None:
        parser.error(tr("Подай --tickers ..., --cleanup или --legend.", "Pass --tickers ..., --cleanup, or --legend."))
    
    backend = JournalFundamentalsCacheBackend()
    if args.cleanup is not None:
        cutoff = (
            datetime.date.today() - datetime.timedelta(days=max(0, args.cleanup))
        ).isoformat()
        deleted = backend.prune(cutoff)
        print(f"{CYAN}{tr('Изтрити остарели фундаментални записи', 'Deleted stale fundamental cache rows')}: {deleted} (< {cutoff}){RESET}")

    if not args.tickers:
        return
    
    if not args.tickers:
        parser.error(tr("Подай --tickers ..., --cleanup или --legend.", "Pass --tickers ..., --cleanup, or --legend."))
    
    symbols = list(dict.fromkeys(t.strip().upper() for t in args.tickers if t.strip()))
    snapshots = get_fundamentals(
        symbols,
        backend=backend,
        force_refresh=args.refresh,
        )
    
    live_prices = (
        None
        if args.cached_price
        else fetch_live_prices(
            symbols,
            attempts=(("1d", "1m"), ("5d", "15m"), ("5d", "1d")),
            strict=False,
        )
    )

    print_fundamentals_table(symbols, snapshots, live_prices=live_prices)

if __name__ == "__main__":
    main()