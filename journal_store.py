from __future__ import annotations

import json
import shutil 
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

DEFAULT_JOURNAL_DB_PATH = Path(__file__).resolve().with_name("swing_journal.db")
CURRENT_SCHEMA_VERSION = 3


@dataclass(frozen=True)
class AccountDTO:
    account_id: str
    account_alias: str
    executions_count: int = 0


@dataclass(frozen=True)
class ExecutionDTO:
    exec_id: str
    account_id: str
    symbol: str
    side: str
    qty: float
    price: float
    commission: float
    realized_pnl: float
    dt: str
    currency: str
    trade_id: str = ""
    order_id: str = ""
    orig_order_id: str = ""
    close_price: float | None = None


@dataclass(frozen=True)
class PositionSnapshotDTO:
    account_id: str
    position_key: str
    symbol: str
    currency: str
    quantity: float
    conid: str | None = None
    mark_price: float | None = None
    open_price: float | None = None
    unrealized_pnl: float | None = None
    open_datetime: str = ""
    snapshot_at: str = ""


@dataclass(frozen=True)
class PriceLegDTO:
    qty: float
    price: float


@dataclass(frozen=True)
class CampaignStopDTO:
    campaign_id: str
    account_id: str
    symbol: str
    initial_sl: float
    current_sl: float
    initial_risk_amt: float
    updated_at: str
    sl_legs: tuple[PriceLegDTO, ...] = ()
    tp_legs: tuple[PriceLegDTO, ...] = ()


@dataclass(frozen=True)
class TradePlanDTO:
    id: int
    plan_date: str
    ticker: str
    qty: int
    entry_price: float
    executed_entry_price: float | None
    sl_price: float
    tp_price: float
    mode: str
    plan_type: str
    status: str
    note: str
    created_at: str

@dataclass(frozen=True)
class CalendarEventDTO:
    label: str
    event_date: str  # YYYY-MM-DD

@dataclass(frozen=True)
class FundamentalSnapshotDTO:
    """Кеширани счетоводни и профилни данни за една компания (1 ред на symbol)."""

    symbol: str
    fetched_date: str               # YYYY-MM-DD
    expires_date: str               # YYYY-MM-DD (максимален TTL, напр. +30 дни)
    last_earnings_date: str | None = None

    sector: str = ""
    industry: str = ""
    is_reit: bool = False
    is_financial: bool = False

    currency: str = "USD"
    reference_price: float | None = None
    market_cap: float | None = None
    shares_outstanding: float | None = None
    trailing_eps: float | None = None
    forward_eps: float | None = None
    ffo_per_share_ttm: float | None = None

    total_debt: float | None = None
    total_cash: float | None = None
    ebitda: float | None = None
    free_cashflow: float | None = None
    revenue_ttm: float | None = None
    interest_cov: float | None = None

    rev_growth_pct: float | None = None
    earnings_growth_pct: float | None = None
    gross_margin_pct: float | None = None
    operating_margin_pct: float | None = None
    roe_pct: float | None = None
    short_float_pct: float | None = None
    avg_volume_10d: float | None = None

    def _effective_price(self, price: float | None) -> float | None:
        candidate = price if (price is not None and price > 0) else self.reference_price
        return candidate if (candidate is not None and candidate > 0) else None

    def trailing_pe(self, price: float | None = None) -> float | None:
        p = self._effective_price(price)
        if p and self.trailing_eps and self.trailing_eps > 0:
            return p / self.trailing_eps
        return None

    def forward_pe(self, price: float | None = None) -> float | None:
        p = self._effective_price(price)
        if p and self.forward_eps and self.forward_eps > 0:
            return p / self.forward_eps
        return None

    def price_to_ffo(self, price: float | None = None) -> float | None:
        p = self._effective_price(price)
        if self.is_reit and p and self.ffo_per_share_ttm and self.ffo_per_share_ttm > 0:
            return p / self.ffo_per_share_ttm
        return None

    def scaled_market_cap(self, price: float | None = None) -> float | None:
        p = self._effective_price(price)
        if p and self.shares_outstanding and self.shares_outstanding > 0:
            return p * self.shares_outstanding
        if (
            p
            and self.market_cap
            and self.market_cap > 0
            and self.reference_price
            and self.reference_price > 0
        ):
            return self.market_cap * (p / self.reference_price)
        return self.market_cap

    def fcf_yield_pct(self, price: float | None = None) -> float | None:
        mcap = self.scaled_market_cap(price)
        if mcap and mcap > 0 and self.free_cashflow is not None:
            return (self.free_cashflow / mcap) * 100.0
        return None

    def price_to_sales(self, price: float | None = None) -> float | None:
        mcap = self.scaled_market_cap(price)
        if mcap and mcap > 0 and self.revenue_ttm and self.revenue_ttm > 0:
            return mcap / self.revenue_ttm
        return None

    @property
    def net_debt_to_ebitda(self) -> float | None:
        if self.is_financial or self.total_debt is None or self.total_cash is None:
            return None
        if not self.ebitda or self.ebitda <= 0:
            return None
        return (self.total_debt - self.total_cash) / self.ebitda

    @property
    def cash_to_debt(self) -> float | None:
        if self.is_financial or self.total_cash is None or not self.total_debt or self.total_debt <= 0:
            return None
        return self.total_cash / self.total_debt

    def peg(self, price: float | None = None) -> float | None:
        pe = self.forward_pe(price) or self.trailing_pe(price)
        growth = self.earnings_growth_pct
        if growth is None and self.trailing_eps and self.forward_eps and self.trailing_eps > 0:
            growth = (self.forward_eps / self.trailing_eps - 1.0) * 100.0
        if pe and pe > 0 and growth and growth > 0:
            return pe / growth
        return None


def backup_database_file(db_path: Path, target_version: int) -> Path | None:
    if not db_path.exists() or db_path.stat().st_size == 0:
        return None

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    dest_dir = db_path.parent / "data" / "backups"
    dest_dir.mkdir(parents=True, exist_ok=True)

    bak_path = dest_dir / f"{db_path.name}.bak_v{target_version}_{stamp}"
    shutil.copy2(db_path, bak_path)
    return bak_path


def _legs_to_json(legs: tuple[PriceLegDTO, ...]) -> str:
    return json.dumps([{"qty": leg.qty, "price": leg.price} for leg in legs])


def _legs_from_json(raw: str | None) -> tuple[PriceLegDTO, ...]:
    if not raw or not raw.strip():
        return ()
    return tuple(PriceLegDTO(qty=float(x["qty"]), price=float(x["price"])) for x in json.loads(raw))

class JournalStore:
    def __init__(self, db_path: str | Path = DEFAULT_JOURNAL_DB_PATH) -> None:
        self.db_path = Path(db_path)
        self._ensure_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        return conn

    def _ensure_schema(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS schema_migrations (
                    version INTEGER PRIMARY KEY,
                    applied_at TEXT NOT NULL
                )
                """
            )
            row = conn.execute("SELECT COALESCE(MAX(version), 0) FROM schema_migrations").fetchone()
            applied_ver = int(row[0]) if row else 0
            if applied_ver >= CURRENT_SCHEMA_VERSION:
                return

            backup_database_file(self.db_path, CURRENT_SCHEMA_VERSION)

            if applied_ver < 2:
                # With version 2 the calendar cache is introduced  
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS calendar_cache (
                        symbol TEXT NOT NULL,
                        fetched_date TEXT NOT NULL,
                        events_json TEXT NOT NULL,
                        PRIMARY KEY (symbol, fetched_date)
                    )
                    """
                )
                conn.execute(
                    "INSERT OR IGNORE INTO schema_migrations(version, applied_at) VALUES (2, ?)",
                    (datetime.now().strftime("%Y-%m-%d %H:%M:%S"),),
                )

            if applied_ver < 3:
                conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS regime_cache (
                        id INTEGER PRIMARY KEY CHECK (id = 1),
                        fetched_date TEXT NOT NULL,
                        score INTEGER NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS fundamentals_cache (
                        symbol TEXT PRIMARY KEY,
                        fetched_date TEXT NOT NULL,
                        expires_date TEXT NOT NULL,
                        last_earnings_date TEXT,
                        sector TEXT NOT NULL DEFAULT '',
                        industry TEXT NOT NULL DEFAULT '',
                        is_reit INTEGER NOT NULL DEFAULT 0,
                        is_financial INTEGER NOT NULL DEFAULT 0,
                        currency TEXT NOT NULL DEFAULT 'USD',
                        reference_price REAL,
                        market_cap REAL,
                        shares_outstanding REAL,
                        trailing_eps REAL,
                        forward_eps REAL,
                        ffo_per_share_ttm REAL,
                        total_debt REAL,
                        total_cash REAL,
                        ebitda REAL,
                        free_cashflow REAL,
                        revenue_ttm REAL,
                        interest_cov REAL,
                        rev_growth_pct REAL,
                        earnings_growth_pct REAL,
                        gross_margin_pct REAL,
                        operating_margin_pct REAL,
                        roe_pct REAL,
                        short_float_pct REAL,
                        avg_volume_10d REAL
                    );
                    """
                )
                conn.execute(
                    "INSERT OR IGNORE INTO schema_migrations(version, applied_at) VALUES (3, ?)",
                    (datetime.now().strftime("%Y-%m-%d %H:%M:%S"),),
                )

            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS accounts (
                    account_id TEXT PRIMARY KEY,
                    account_alias TEXT NOT NULL DEFAULT 'Empty'
                );
                CREATE TABLE IF NOT EXISTS executions (
                    exec_id TEXT NOT NULL,
                    trade_id TEXT,
                    order_id TEXT,
                    orig_order_id TEXT,
                    symbol TEXT,
                    side TEXT,
                    qty REAL,
                    price REAL,
                    commission REAL,
                    realized_pnl REAL,
                    dt TEXT,
                    currency TEXT,
                    account_id TEXT NOT NULL,
                    close_price REAL,
                    PRIMARY KEY (account_id, exec_id)
                );
                CREATE TABLE IF NOT EXISTS campaign_stops (
                    campaign_id TEXT PRIMARY KEY,
                    symbol TEXT,
                    initial_sl REAL,
                    current_sl REAL,
                    initial_risk_amt REAL,
                    updated_at TEXT,
                    account_id TEXT,
                    sl_legs TEXT,
                    tp_legs TEXT
                );
                CREATE TABLE IF NOT EXISTS positions_current (
                    account_id TEXT NOT NULL,
                    position_key TEXT NOT NULL,
                    conid TEXT,
                    currency TEXT,
                    symbol TEXT NOT NULL,
                    quantity REAL NOT NULL,
                    mark_price REAL,
                    open_price REAL,
                    unrealized_pnl REAL,
                    open_datetime TEXT,
                    snapshot_at TEXT NOT NULL,
                    PRIMARY KEY (account_id, position_key)
                );
                CREATE TABLE IF NOT EXISTS position_snapshot_meta (
                    account_id TEXT PRIMARY KEY,
                    snapshot_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS trade_plans (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    plan_date TEXT NOT NULL,
                    ticker TEXT NOT NULL,
                    qty INTEGER NOT NULL,
                    entry_price REAL NOT NULL,
                    executed_entry_price REAL,
                    sl_price REAL NOT NULL DEFAULT 0,
                    tp_price REAL NOT NULL DEFAULT 0,
                    mode TEXT NOT NULL DEFAULT 'D',
                    plan_type TEXT NOT NULL DEFAULT 'SWING',
                    status TEXT NOT NULL DEFAULT 'PENDING',
                    note TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_executions_account_symbol_dt
                    ON executions(account_id, symbol, dt);
                CREATE INDEX IF NOT EXISTS idx_campaign_stops_account
                    ON campaign_stops(account_id, campaign_id);
                """
            )
            conn.execute(
                "INSERT OR IGNORE INTO schema_migrations(version, applied_at) VALUES (?, ?)",
                (CURRENT_SCHEMA_VERSION, datetime.now().strftime("%Y-%m-%d %H:%M:%S")),
            )

    def upsert_account(self, account_id: str, account_alias: str) -> None:
        alias = account_alias.strip() or "Empty"
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO accounts(account_id, account_alias) VALUES (?, ?)
                ON CONFLICT(account_id) DO UPDATE SET account_alias = excluded.account_alias
                """,
                (account_id.strip(), alias),
            )

    def list_accounts(self) -> list[AccountDTO]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT a.account_id, a.account_alias, COUNT(e.exec_id) AS cnt
                FROM accounts a
                LEFT JOIN executions e ON e.account_id = a.account_id
                GROUP BY a.account_id, a.account_alias
                ORDER BY a.account_id
                """
            ).fetchall()
        return [AccountDTO(r["account_id"], r["account_alias"] or "Empty", int(r["cnt"])) for r in rows]

    def save_executions(self, items: list[ExecutionDTO]) -> int:
        inserted = 0
        with self._connect() as conn:
            for item in items:
                cur = conn.execute(
                    """
                    INSERT OR IGNORE INTO executions
                    (exec_id, trade_id, order_id, orig_order_id, symbol, side, qty, price,
                     commission, realized_pnl, dt, currency, account_id, close_price)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        item.exec_id, item.trade_id, item.order_id, item.orig_order_id,
                        item.symbol, item.side, item.qty, item.price, item.commission,
                        item.realized_pnl, item.dt, item.currency, item.account_id, item.close_price,
                    ),
                )
                inserted += cur.rowcount
                conn.execute(
                    """
                    UPDATE executions
                    SET currency = ?, close_price = COALESCE(?, close_price)
                    WHERE exec_id = ? AND account_id = ?
                    """,
                    (item.currency, item.close_price, item.exec_id, item.account_id),
                )
        return inserted

    def replace_positions_snapshot(self, account_id: str, items: list[PositionSnapshotDTO]) -> int:
        snapshot_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with self._connect() as conn:
            conn.execute("DELETE FROM positions_current WHERE account_id = ?", (account_id,))
            for p in items:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO positions_current
                    (account_id, position_key, conid, currency, symbol, quantity,
                     mark_price, open_price, unrealized_pnl, open_datetime, snapshot_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        account_id, p.position_key, p.conid, p.currency, p.symbol, p.quantity,
                        p.mark_price, p.open_price, p.unrealized_pnl, p.open_datetime, snapshot_at,
                    ),
                )
            conn.execute(
                "INSERT OR REPLACE INTO position_snapshot_meta(account_id, snapshot_at) VALUES (?, ?)",
                (account_id, snapshot_at),
            )
        return len(items)

    def get_campaign_stops(self, account_id: str) -> dict[str, CampaignStopDTO]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM campaign_stops WHERE account_id = ?", (account_id,)
            ).fetchall()
        return {
            r["campaign_id"]: CampaignStopDTO(
                campaign_id=r["campaign_id"],
                account_id=r["account_id"],
                symbol=r["symbol"],
                initial_sl=float(r["initial_sl"] or 0.0),
                current_sl=float(r["current_sl"] or 0.0),
                initial_risk_amt=float(r["initial_risk_amt"] or 0.0),
                updated_at=r["updated_at"] or "",
                sl_legs=_legs_from_json(r["sl_legs"]),
                tp_legs=_legs_from_json(r["tp_legs"]),
            )
            for r in rows
        }

    def save_campaign_stop(self, stop: CampaignStopDTO) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO campaign_stops
                (campaign_id, symbol, initial_sl, current_sl, initial_risk_amt,
                 updated_at, account_id, sl_legs, tp_legs)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(campaign_id) DO UPDATE SET
                    initial_sl = excluded.initial_sl,
                    current_sl = excluded.current_sl,
                    initial_risk_amt = excluded.initial_risk_amt,
                    updated_at = excluded.updated_at,
                    sl_legs = excluded.sl_legs,
                    tp_legs = excluded.tp_legs
                """,
                (
                    stop.campaign_id, stop.symbol, stop.initial_sl, stop.current_sl,
                    stop.initial_risk_amt, stop.updated_at, stop.account_id,
                    _legs_to_json(stop.sl_legs), _legs_to_json(stop.tp_legs),
                ),
            )

    @staticmethod
    def _row_to_plan(r: sqlite3.Row) -> TradePlanDTO:
        return TradePlanDTO(
            id=int(r["id"]),
            plan_date=r["plan_date"],
            ticker=r["ticker"],
            qty=int(r["qty"]),
            entry_price=float(r["entry_price"]),
            executed_entry_price=float(r["executed_entry_price"]) if r["executed_entry_price"] is not None else None,
            sl_price=float(r["sl_price"] or 0.0),
            tp_price=float(r["tp_price"] or 0.0),
            mode=r["mode"],
            plan_type=r["plan_type"],
            status=r["status"],
            note=r["note"] or "",
            created_at=r["created_at"],
        )

    def create_plan(self, plan: TradePlanDTO) -> int:
        with self._connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO trade_plans
                (plan_date, ticker, qty, entry_price, sl_price, tp_price, mode, plan_type, status, note, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'PENDING', ?, ?)
                """,
                (
                    plan.plan_date, plan.ticker, plan.qty, plan.entry_price,
                    plan.sl_price, plan.tp_price, plan.mode, plan.plan_type,
                    plan.note, plan.created_at,
                ),
            )
            return int(cur.lastrowid)

    def get_plan(self, plan_id: int) -> TradePlanDTO | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM trade_plans WHERE id = ?", (plan_id,)).fetchone()
        return self._row_to_plan(row) if row else None

    def update_plan(self, plan: TradePlanDTO) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE trade_plans
                SET plan_date = ?, qty = ?, entry_price = ?, executed_entry_price = ?,
                    sl_price = ?, tp_price = ?, mode = ?, plan_type = ?, status = ?, note = ?
                WHERE id = ?
                """,
                (
                    plan.plan_date, plan.qty, plan.entry_price, plan.executed_entry_price,
                    plan.sl_price, plan.tp_price, plan.mode, plan.plan_type,
                    plan.status, plan.note, plan.id,
                ),
            )

    def list_plans(
        self,
        status: str = "PENDING",
        mode: str | None = None,
        plan_type: str | None = None,
    ) -> list[TradePlanDTO]:
        clauses = ["status = ?"]
        params: list[str] = [status]
        if mode:
            clauses.append("mode = ?")
            params.append(mode.upper())
        if plan_type:
            clauses.append("plan_type = ?")
            params.append(plan_type)
        sql = f"SELECT * FROM trade_plans WHERE {' AND '.join(clauses)} ORDER BY ticker ASC, plan_date ASC, id ASC"
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [self._row_to_plan(r) for r in rows]

    def delete_plan(self, plan_id: int) -> bool:
        with self._connect() as conn:
            cur = conn.execute("DELETE FROM trade_plans WHERE id = ?", (plan_id,))
            return cur.rowcount > 0

    def list_archived_plans(
        self,
        since_date: str | None = None,
        mode: str | None = None,
        plan_type: str | None = None,
    ) -> list[TradePlanDTO]:
        clauses = ["status != 'PENDING'"]
        params: list[str] = []
        if since_date:
            clauses.append("plan_date >= ?")
            params.append(since_date)
        if mode:
            clauses.append("mode = ?")
            params.append(mode.upper())
        if plan_type:
            clauses.append("plan_type = ?")
            params.append(plan_type)
        sql = (
            f"SELECT * FROM trade_plans WHERE {' AND '.join(clauses)} "
            "ORDER BY plan_date DESC, id DESC"
        )
        with self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [self._row_to_plan(r) for r in rows]

    def list_executions(self, account_id: str) -> list[ExecutionDTO]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT exec_id, account_id, symbol, side, qty, price,
                       commission, realized_pnl, dt, currency,
                       trade_id, order_id, orig_order_id, close_price
                FROM executions
                WHERE account_id = ?
                ORDER BY symbol, dt, exec_id
                """,
                (account_id,),
            ).fetchall()
        return [
            ExecutionDTO(
                exec_id=r["exec_id"],
                account_id=r["account_id"],
                symbol=r["symbol"],
                side=r["side"] or "",
                qty=float(r["qty"] or 0.0),
                price=float(r["price"] or 0.0),
                commission=float(r["commission"] or 0.0),
                realized_pnl=float(r["realized_pnl"] or 0.0),
                dt=r["dt"] or "",
                currency=r["currency"] or "N/A",
                trade_id=r["trade_id"] or "",
                order_id=r["order_id"] or "",
                orig_order_id=r["orig_order_id"] or "",
                close_price=float(r["close_price"]) if r["close_price"] is not None else None,
            )
            for r in rows
        ]

    def list_positions_snapshot(self, account_id: str) -> tuple[list[PositionSnapshotDTO], bool]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT account_id, position_key, symbol, currency, quantity,
                       conid, mark_price, open_price, unrealized_pnl,
                       open_datetime, snapshot_at
                FROM positions_current
                WHERE account_id = ?
                ORDER BY currency, symbol
                """,
                (account_id,),
            ).fetchall()
            meta = conn.execute(
                "SELECT 1 FROM position_snapshot_meta WHERE account_id = ?",
                (account_id,),
            ).fetchone()
        items = [
            PositionSnapshotDTO(
                account_id=r["account_id"],
                position_key=r["position_key"],
                symbol=r["symbol"],
                currency=r["currency"] or "N/A",
                quantity=float(r["quantity"] or 0.0),
                conid=r["conid"],
                mark_price=float(r["mark_price"]) if r["mark_price"] is not None else None,
                open_price=float(r["open_price"]) if r["open_price"] is not None else None,
                unrealized_pnl=float(r["unrealized_pnl"]) if r["unrealized_pnl"] is not None else None,
                open_datetime=r["open_datetime"] or "",
                snapshot_at=r["snapshot_at"] or "",
            )
            for r in rows
        ]
        return items, (meta is not None)
    
    def load_calendar_cache(
        self, fetched_date: str, symbols: list[str]
    ) -> dict[str, tuple[CalendarEventDTO, ...]]:
        clean = [s.strip().upper() for s in symbols if s and s.strip()]
        if not clean:
            return {}
        placeholders = ", ".join("?" for _ in clean)
        with self._connect() as conn:
            conn.execute("DELETE FROM calendar_cache WHERE fetched_date != ?", (fetched_date,))
            rows = conn.execute(
                f"""
                SELECT symbol, events_json
                FROM calendar_cache
                WHERE fetched_date = ? AND symbol IN ({placeholders})
                """,
                [fetched_date, *clean],
            ).fetchall()
        result: dict[str, tuple[CalendarEventDTO, ...]] = {}
        for r in rows:
            raw_items = json.loads(r["events_json"]) if r["events_json"] else []
            result[r["symbol"]] = tuple(
                CalendarEventDTO(label=item["label"], event_date=item["event_date"])
                for item in raw_items
            )
        return result

    def save_calendar_cache(
        self,
        fetched_date: str,
        entries: dict[str, tuple[CalendarEventDTO, ...]],
    ) -> None:
        if not entries:
            return
        with self._connect() as conn:
            conn.execute("DELETE FROM calendar_cache WHERE fetched_date != ?", (fetched_date,))
            for symbol, events in entries.items():
                payload = json.dumps(
                    [{"label": ev.label, "event_date": ev.event_date} for ev in events]
                )
                conn.execute(
                    """
                    INSERT OR REPLACE INTO calendar_cache (symbol, fetched_date, events_json)
                    VALUES (?, ?, ?)
                    """,
                    (symbol.strip().upper(), fetched_date, payload),
                )

    def load_latest_regime(self) -> tuple[str, int] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT fetched_date, score FROM regime_cache WHERE id = 1"
            ).fetchone()
        if row is None:
            return None
        return str(row["fetched_date"]), int(row["score"])

    def save_latest_regime(self, fetched_date: str, score: int) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO regime_cache (id, fetched_date, score)
                VALUES (1, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    fetched_date = excluded.fetched_date,
                    score = excluded.score
                """,
                (fetched_date, int(score)),
            )

    @staticmethod
    def _row_to_fundamental(r: sqlite3.Row) -> FundamentalSnapshotDTO:
        return FundamentalSnapshotDTO(
            symbol=r["symbol"],
            fetched_date=r["fetched_date"],
            expires_date=r["expires_date"],
            last_earnings_date=r["last_earnings_date"],
            sector=r["sector"] or "",
            industry=r["industry"] or "",
            is_reit=bool(r["is_reit"]),
            is_financial=bool(r["is_financial"]),
            currency=r["currency"] or "USD",
            reference_price=r["reference_price"],
            market_cap=r["market_cap"],
            shares_outstanding=r["shares_outstanding"],
            trailing_eps=r["trailing_eps"],
            forward_eps=r["forward_eps"],
            ffo_per_share_ttm=r["ffo_per_share_ttm"],
            total_debt=r["total_debt"],
            total_cash=r["total_cash"],
            ebitda=r["ebitda"],
            free_cashflow=r["free_cashflow"],
            revenue_ttm=r["revenue_ttm"],
            interest_cov=r["interest_cov"],
            rev_growth_pct=r["rev_growth_pct"],
            earnings_growth_pct=r["earnings_growth_pct"],
            gross_margin_pct=r["gross_margin_pct"],
            operating_margin_pct=r["operating_margin_pct"],
            roe_pct=r["roe_pct"],
            short_float_pct=r["short_float_pct"],
            avg_volume_10d=r["avg_volume_10d"],
        )

    def load_fundamentals(self, symbols: list[str]) -> dict[str, FundamentalSnapshotDTO]:
        clean = [s.strip().upper() for s in symbols if s and s.strip()]
        if not clean:
            return {}
        placeholders = ", ".join("?" for _ in clean)
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM fundamentals_cache WHERE symbol IN ({placeholders})",
                clean,
            ).fetchall()
        return {r["symbol"]: self._row_to_fundamental(r) for r in rows}

    def save_fundamentals(self, items: list[FundamentalSnapshotDTO]) -> None:
        if not items:
            return
        with self._connect() as conn:
            conn.executemany(
                """
                INSERT OR REPLACE INTO fundamentals_cache (
                    symbol, fetched_date, expires_date, last_earnings_date,
                    sector, industry, is_reit, is_financial, currency,
                    reference_price, market_cap, shares_outstanding,
                    trailing_eps, forward_eps, ffo_per_share_ttm,
                    total_debt, total_cash, ebitda, free_cashflow, revenue_ttm,
                    interest_cov, rev_growth_pct, earnings_growth_pct,
                    gross_margin_pct, operating_margin_pct, roe_pct,
                    short_float_pct, avg_volume_10d
                ) VALUES (
                    ?, ?, ?, ?,
                    ?, ?, ?, ?, ?,
                    ?, ?, ?,
                    ?, ?, ?,
                    ?, ?, ?, ?, ?,
                    ?, ?, ?,
                    ?, ?, ?,
                    ?, ?
                )
                """,
                [
                    (
                        it.symbol.strip().upper(),
                        it.fetched_date,
                        it.expires_date,
                        it.last_earnings_date,
                        it.sector,
                        it.industry,
                        int(it.is_reit),
                        int(it.is_financial),
                        it.currency,
                        it.reference_price,
                        it.market_cap,
                        it.shares_outstanding,
                        it.trailing_eps,
                        it.forward_eps,
                        it.ffo_per_share_ttm,
                        it.total_debt,
                        it.total_cash,
                        it.ebitda,
                        it.free_cashflow,
                        it.revenue_ttm,
                        it.interest_cov,
                        it.rev_growth_pct,
                        it.earnings_growth_pct,
                        it.gross_margin_pct,
                        it.operating_margin_pct,
                        it.roe_pct,
                        it.short_float_pct,
                        it.avg_volume_10d,
                    )
                    for it in items
                ],
            )

    def prune_fundamentals_cache(self, cutoff_date: str) -> int:
        with self._connect() as conn:
            cur = conn.execute(
                "DELETE FROM fundamentals_cache WHERE fetched_date < ?",
                (cutoff_date,),
            )
            return cur.rowcount