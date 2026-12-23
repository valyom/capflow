from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import date
import json
from pathlib import Path

from journal_store import JournalStore


@dataclass(frozen=True)
class RegimeSnapshot:
    fetched_date: str
    score: int


class RegimeCacheBackend(ABC):
    @abstractmethod
    def load(self, fetched_date: str | None = None) -> RegimeSnapshot | None:
        """Връща кеширания режим за конкретна дата или последния записан."""

    @abstractmethod
    def save(self, fetched_date: str, score: int) -> None:
        """Записва дневната оценка на пазарния режим."""


class FileRegimeCacheBackend(RegimeCacheBackend):
    def __init__(self, cache_path: Path | str = Path("./data/cache/market_regime.json")) -> None:
        self._path = Path(cache_path)

    def load(self, fetched_date: str | None = None) -> RegimeSnapshot | None:
        if not self._path.exists():
            return None
        try:
            payload = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, TypeError):
            return None

        saved_date = payload.get("fetched_date")
        score = payload.get("score")
        if not isinstance(saved_date, str) or not isinstance(score, int) or isinstance(score, bool):
            return None
        if fetched_date is not None and saved_date != fetched_date:
            return None
        return RegimeSnapshot(fetched_date=saved_date, score=score)

    def save(self, fetched_date: str, score: int) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"fetched_date": fetched_date, "score": int(score)}
        tmp_path = self._path.with_suffix(self._path.suffix + ".tmp")
        tmp_path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        tmp_path.replace(self._path)


class JournalRegimeCacheBackend(RegimeCacheBackend):
    def __init__(self, store: JournalStore | None = None) -> None:
        self._store = store if store is not None else JournalStore()

    def load(self, fetched_date: str | None = None) -> RegimeSnapshot | None:
        latest = self._store.load_latest_regime()
        if latest is None:
            return None
        saved_date, score = latest
        if fetched_date is not None and saved_date != fetched_date:
            return None
        return RegimeSnapshot(fetched_date=saved_date, score=score)

    def save(self, fetched_date: str, score: int) -> None:
        self._store.save_latest_regime(fetched_date, score)
        
def today_iso() -> str:
    return date.today().isoformat()
