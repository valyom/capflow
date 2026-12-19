from __future__ import annotations

from abc import ABC, abstractmethod
import asyncio
import datetime
import math
from typing import Callable, Protocol, Sequence

from journal_store import CalendarEventDTO, JournalStore
from prices import fetch_symbol_calendar_dates


GAP_EVENT_LABELS = {"earnings date", "ex-dividend date"}

class CalendarCacheBackend(ABC):
    @abstractmethod
    def load(
        self, fetched_date: str, symbols: list[str]
    ) -> dict[str, tuple[CalendarEventDTO, ...]]:
        """Връща кешираните събития за дадената дата и тикери."""

    @abstractmethod
    def save(
        self,
        fetched_date: str,
        entries: dict[str, tuple[CalendarEventDTO, ...]],
    ) -> None:
        """Записва новите събития за датата и чисти по-старите дати."""


class JournalCalendarCacheBackend(CalendarCacheBackend):
    def __init__(self, store: JournalStore | None = None) -> None:
        self._store = store if store is not None else JournalStore()

    def load(
        self, fetched_date: str, symbols: list[str]
    ) -> dict[str, tuple[CalendarEventDTO, ...]]:
        return self._store.load_calendar_cache(fetched_date, symbols)

    def save(
        self,
        fetched_date: str,
        entries: dict[str, tuple[CalendarEventDTO, ...]],
    ) -> None:
        self._store.save_calendar_cache(fetched_date, entries)


class RequestRateLimiter:
    def __init__(self, requests_per_second: float) -> None:
        if not math.isfinite(requests_per_second) or requests_per_second <= 0:
            raise ValueError("requests_per_second must be greater than zero")

        self._interval = 1.0 / requests_per_second
        self._next_request_time = 0.0
        self._lock = asyncio.Lock()

    async def wait(self) -> None:
        async with self._lock:
            now = asyncio.get_running_loop().time()
            request_time = max(now, self._next_request_time)
            self._next_request_time = request_time + self._interval

        delay = request_time - now
        if delay > 0:
            await asyncio.sleep(delay)


async def _fetch_one(
    symbol: str,
    semaphore: asyncio.Semaphore,
    limiter: RequestRateLimiter,
    fetcher: Callable[[str], list[tuple[str, datetime.date]]],
    retry_delay: float,
) -> tuple[str, tuple[CalendarEventDTO, ...] | None]:
    for attempt in range(2):
        async with semaphore:
            await limiter.wait()
            try:
                raw_events = await asyncio.to_thread(fetcher, symbol)
                dtos = tuple(
                    CalendarEventDTO(label=label, event_date=ev_date.isoformat())
                    for label, ev_date in raw_events
                )
                return symbol, dtos
            except Exception:
                if attempt == 0:
                    await asyncio.sleep(retry_delay)
    return symbol, None


async def _fetch_missing_async(
    symbols: list[str],
    fetcher: Callable[[str], list[tuple[str, datetime.date]]],
    max_concurrency: int,
    requests_per_second: float,
    retry_delay: float,
) -> dict[str, tuple[CalendarEventDTO, ...]]:
    semaphore = asyncio.Semaphore(max_concurrency)
    limiter = RequestRateLimiter(requests_per_second)
    results = await asyncio.gather(
        *(
            _fetch_one(sym, semaphore, limiter, fetcher, retry_delay)
            for sym in symbols
        )
    )
    return {sym: dtos for sym, dtos in results if dtos is not None}


def get_upcoming_events(
    symbols: Sequence[str],
    within_days: int = 14,
    backend: CalendarCacheBackend | None = None,
    fetcher: Callable[[str], list[tuple[str, datetime.date]]] = fetch_symbol_calendar_dates,
    max_concurrency: int = 3,
    requests_per_second: float = 3.0,
    retry_delay: float = 1.5,
    today: datetime.date | None = None,
) -> dict[str, list[tuple[CalendarEventDTO, int]]]:
    """
    Връща {symbol: [(CalendarEventDTO, days_left), ...]} за събития в [0, within_days].
    Първо чете дневния кеш; за липсващите тикери тегли асинхронно и записва само успешните.
    """
    clean_symbols = list(dict.fromkeys(s.strip().upper() for s in symbols if s and s.strip()))
    if not clean_symbols:
        return {}

    ref_date = today or datetime.date.today()
    date_key = ref_date.isoformat()
    store = backend if backend is not None else JournalCalendarCacheBackend()

    cached = store.load_calendar_cache(date_key, clean_symbols)
    missing = [sym for sym in clean_symbols if sym not in cached]

    if missing:
        fetched = asyncio.run(
            _fetch_missing_async(
                symbols=missing,
                fetcher=fetcher,
                max_concurrency=max_concurrency,
                requests_per_second=requests_per_second,
                retry_delay=retry_delay,
            )
        )
        if fetched:
            store.save_calendar_cache(date_key, fetched)
            cached.update(fetched)

    filtered: dict[str, list[tuple[CalendarEventDTO, int]]] = {}
    for sym in clean_symbols:
        matches: list[tuple[CalendarEventDTO, int]] = []
        for ev in cached.get(sym, ()):
            ev_date = datetime.date.fromisoformat(ev.event_date)
            days_left = (ev_date - ref_date).days
            if 0 <= days_left <= within_days:
                matches.append((ev, days_left))
        if matches:
            matches.sort(key=lambda pair: pair[1])
            filtered[sym] = matches
    return filtered
