import csv
import sqlite3
import warnings
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Callable, Iterable, Literal


DEFAULT_DATABASE_PATH = Path(__file__).resolve().with_name("trades.sqlite3")
DEFAULT_PORTFOLIO_NAME = "Default"


@dataclass(frozen=True)
class Trade:
    trade_id: str
    executed_at: datetime
    isin: str
    ticker: str
    name: str
    shares: Decimal
    price_per_share: Decimal
    total: Decimal


@dataclass(frozen=True)
class InstrumentListingMetadata:
    name: str
    ter: str | None
    ytm: str | None
    duration: str | None


@dataclass(frozen=True)
class InstrumentListing:
    instrument_listing_id: int
    isin: str
    ticker: str
    exchange: str
    name: str


@dataclass(frozen=True)
class CashTransaction:
    transaction_id: str
    occurred_at: datetime
    action: str
    amount: Decimal
    currency: str
    notes: str


@dataclass(frozen=True)
class PortfolioPosition:
    ticker: str
    isin: str | None = ""
    name: str| None = ""
    shares: Decimal| None = Decimal("0")
    invested: Decimal| None = Decimal("0")
    exchange: str = ""
    currency: str = "EUR"

@dataclass(frozen=True)
class PortfolioSnapshot:
    portfolio_id: int | None
    invested: Decimal
    withdrawn: Decimal
    cash: Decimal
    positions: tuple[PortfolioPosition, ...]
    commissions: Decimal = Decimal(0)

@dataclass(frozen=True)
class AccountSummary:
    account_id: int
    broker: str
    name: str
    external_account_id: str

def _decimal(value: str | None, column: str, line_number: int) -> Decimal:
    try:
        result = Decimal(value)
    except (InvalidOperation, TypeError) as error:
        raise ValueError(f"CSV line {line_number}: invalid {column}: {value!r}") from error
    if not result.is_finite():
        raise ValueError(f"CSV line {line_number}: {column} must be finite")
    return result


def _parse_timestamp(value: str | None, line_number: int) -> datetime:
    if not isinstance(value, str):
        raise ValueError(f"CSV line {line_number}: invalid Time (UTC)")
    try:
        occurred_at = datetime.fromisoformat(value)
    except ValueError as error:
        raise ValueError(f"CSV line {line_number}: invalid Time (UTC)") from error
    if occurred_at.tzinfo is None or occurred_at.utcoffset() is None:
        raise ValueError(f"CSV line {line_number}: Time (UTC) must include a timezone")
    return occurred_at.astimezone(timezone.utc)


def _read_csv(csv_path: Path) -> tuple[list[Trade], list[CashTransaction]]:
    trades = []
    transactions = []
    with csv_path.open(encoding="utf-8-sig", newline="") as source:
        reader = csv.DictReader(source)
        if reader.fieldnames is None:
            raise ValueError(f"{csv_path}: CSV is empty")
        missing_columns = IMPORT_COLUMNS.difference(reader.fieldnames)
        if missing_columns:
            raise ValueError(
                f"{csv_path}: missing required columns: {', '.join(sorted(missing_columns))}"
            )

        for line_number, row in enumerate(reader, start=2):
            if None in row:
                warnings.warn(
                    f"{csv_path}: CSV line {line_number}: skipped row with extra values",
                    UserWarning,
                    stacklevel=2,
                )
                continue

            action_value = (row["Action"] or "").strip()
            trade_action = action_value.rsplit(" ", maxsplit=1)[-1].casefold()
            if trade_action in {"buy", "sell"}:
                missing_trade_columns = REQUIRED_COLUMNS.difference(reader.fieldnames)
                if missing_trade_columns:
                    warnings.warn(
                        f"{csv_path}: CSV line {line_number}: trade row is missing "
                        f"columns: {', '.join(sorted(missing_trade_columns))}",
                        UserWarning,
                        stacklevel=2,
                    )
                    continue
                try:
                    trades.append(_parse_trade(row, trade_action, line_number))
                except ValueError as error:
                    warnings.warn(
                        f"{csv_path}: {error}",
                        UserWarning,
                        stacklevel=2,
                    )
                continue

            transaction_actions = {
                "deposit": "deposit",
                "withdraw": "withdrawal",
                "withdrawal": "withdrawal",
                "dividend": "dividend",
                "interet": "interest",
                "interest": "interest",
            }
            transaction_action = transaction_actions.get(action_value.casefold())
            if transaction_action is None:
                warnings.warn(
                    f"{csv_path}: CSV line {line_number}: skipped unsupported action "
                    f"{row['Action']!r}",
                    UserWarning,
                    stacklevel=2,
                )
                continue

            try:
                currency = (row["Currency (Total)"] or "").strip().upper()
                if currency != "EUR":
                    raise ValueError(
                        f"CSV line {line_number}: transaction currency must be EUR"
                    )
                amount = _decimal(row["Total"], "Total", line_number)
                if amount <= 0:
                    raise ValueError(
                        f"CSV line {line_number}: transaction amount must be positive"
                    )
                transaction_id = (row["ID"] or "").strip()
                if not transaction_id:
                    raise ValueError(f"CSV line {line_number}: ID is required")
                transactions.append(
                    CashTransaction(
                        transaction_id=transaction_id,
                        occurred_at=_parse_timestamp(row["Time (UTC)"], line_number),
                        action=transaction_action,
                        amount=amount,
                        currency=currency,
                        notes=(row.get("Notes") or "").strip(),
                    )
                )
            except ValueError as error:
                warnings.warn(
                    f"{csv_path}: {error}",
                    UserWarning,
                    stacklevel=2,
                )
    return trades, transactions


def _parse_trade(row: dict[str, str | None], action: str, line_number: int) -> Trade:
    if (row["Currency (Price / share)"] or "").strip().upper() != "EUR":
        raise ValueError(f"CSV line {line_number}: price currency must be EUR")
    if (row["Currency (Total)"] or "").strip().upper() != "EUR":
        raise ValueError(f"CSV line {line_number}: total currency must be EUR")

    executed_at = _parse_timestamp(row["Time (UTC)"], line_number)

    quantity = _decimal(row["No. of shares"], "No. of shares", line_number)
    price = _decimal(row["Price / share"], "Price / share", line_number)
    total = _decimal(row["Total"], "Total", line_number)
    if quantity <= 0 or price <= 0 or total <= 0:
        raise ValueError(
            f"CSV line {line_number}: shares, price, and total must be positive"
        )

    trade_id = (row["ID"] or "").strip()
    isin = (row["ISIN"] or "").strip()
    ticker = (row["Ticker"] or "").strip()
    name = (row["Name"] or "").strip()
    if not all((trade_id, isin, ticker, name)):
        raise ValueError(
            f"CSV line {line_number}: ID, ISIN, Ticker, and Name are required"
        )

    return Trade(
        trade_id=trade_id,
        executed_at=executed_at,
        isin=isin,
        ticker=ticker,
        name=name,
        shares=quantity if action == "buy" else -quantity,
        price_per_share=price,
        total=total,
    )


def _connect_database(database_path: str | Path) -> sqlite3.Connection:
    connection = sqlite3.connect(database_path)
    connection.execute("PRAGMA foreign_keys = ON")
    return connection


def _create_trades_table(connection: sqlite3.Connection) -> None:
    connection.execute(
        """
        CREATE TABLE trades (
            trade_id TEXT PRIMARY KEY,
            executed_at TEXT NOT NULL,
            isin TEXT NOT NULL,
            ticker TEXT NOT NULL,
            name TEXT NOT NULL,
            action TEXT NOT NULL DEFAULT 'trade'
                CHECK (action IN ('trade', 'transfer_in', 'transfer_out')),
            shares TEXT NOT NULL,
            price_per_share TEXT NOT NULL,
            currency TEXT NOT NULL DEFAULT 'EUR',
            fx_rate_to_base TEXT NOT NULL DEFAULT '1',
            commission TEXT NOT NULL DEFAULT '0',
            commission_eur TEXT NOT NULL DEFAULT '0',
            total TEXT NOT NULL,
            portfolio_id INTEGER NOT NULL REFERENCES portfolios(portfolio_id),
            account_id INTEGER NOT NULL REFERENCES accounts(account_id),
            instrument_listing_id INTEGER NOT NULL
                REFERENCES instrument_listing(instrument_listing_id)
        )
        """
    )

def _migrate_trades_columns(
    connection: sqlite3.Connection, default_account_id: int
) -> None:
    cols = {row[1] for row in connection.execute("PRAGMA table_info(trades)")}
    alters = [
        ("action", "TEXT NOT NULL DEFAULT 'trade'"),
        ("currency", "TEXT NOT NULL DEFAULT 'EUR'"),
        ("fx_rate_to_base", "TEXT NOT NULL DEFAULT '1'"),
        ("commission", "TEXT NOT NULL DEFAULT '0'"),
        ("commission_eur", "TEXT NOT NULL DEFAULT '0'"),
        ("account_id", f"INTEGER NOT NULL DEFAULT {default_account_id} REFERENCES accounts(account_id)"),
    ]
    for col_name, col_def in alters:
        if col_name not in cols:
            connection.execute(f"ALTER TABLE trades ADD COLUMN {col_name} {col_def}")



def _migrate_cash_table(
    connection: sqlite3.Connection,
    default_portfolio_id: int,
    default_account_id: int,
) -> None:
    exists = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'portfolio_cash_transactions'"
    ).fetchone()
    if not exists:
        connection.execute(
            """
            CREATE TABLE portfolio_cash_transactions (
                transaction_id TEXT PRIMARY KEY,
                portfolio_id INTEGER NOT NULL REFERENCES portfolios(portfolio_id),
                account_id INTEGER NOT NULL REFERENCES accounts(account_id),
                occurred_at TEXT NOT NULL,
                action TEXT NOT NULL CHECK (
                    action IN ('deposit', 'withdrawal', 'dividend', 'interest', 'fx_conversion')
                ),
                amount TEXT NOT NULL,
                currency TEXT NOT NULL,
                fx_rate_to_base TEXT NOT NULL DEFAULT '1',
                amount_eur TEXT NOT NULL,
                fee_eur TEXT NOT NULL DEFAULT '0',
                notes TEXT NOT NULL
            )
            """
        )
        return

    cols = {row[1] for row in connection.execute("PRAGMA table_info(portfolio_cash_transactions)")}
    if "fx_conversion" not in (
        connection.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='portfolio_cash_transactions'"
        ).fetchone()[0]
        or ""
    ):
        connection.execute("DROP INDEX IF EXISTS cash_transactions_by_portfolio_time")
        connection.execute("ALTER TABLE portfolio_cash_transactions RENAME TO cash_tx_old")
        _migrate_cash_table(connection, default_portfolio_id, default_account_id)
        acc_expr = "account_id" if "account_id" in cols else str(default_account_id)
        fx_expr = "fx_rate_to_base" if "fx_rate_to_base" in cols else "'1'"
        eur_expr = "amount_eur" if "amount_eur" in cols else "amount"
        fee_expr = "fee_eur" if "fee_eur" in cols else "'0'"
        connection.execute(
            f"""
            INSERT INTO portfolio_cash_transactions (
                transaction_id, portfolio_id, account_id, occurred_at, action,
                amount, currency, fx_rate_to_base, amount_eur, fee_eur, notes
            )
            SELECT transaction_id, portfolio_id, {acc_expr}, occurred_at, action,
                   amount, currency, {fx_expr}, {eur_expr}, {fee_expr}, notes
            FROM cash_tx_old
            """
        )
        connection.execute("DROP TABLE cash_tx_old")

def _create_instrument_listing_table(connection: sqlite3.Connection) -> None:
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS instrument_listing (
            instrument_listing_id INTEGER PRIMARY KEY AUTOINCREMENT,
            isin TEXT NOT NULL COLLATE NOCASE,
            ticker TEXT NOT NULL COLLATE NOCASE,
            exchange TEXT NOT NULL DEFAULT '' COLLATE NOCASE,
            name TEXT NOT NULL DEFAULT '',
            ter TEXT,
            ytm TEXT,
            duration TEXT,
            UNIQUE (isin, ticker, exchange)
        )
        """
    )


def _create_instrument_reference_table(connection: sqlite3.Connection) -> None:
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS instrument_reference (
            instrument_listing_id INTEGER NOT NULL
                REFERENCES instrument_listing(instrument_listing_id) ON DELETE CASCADE,
            yahoo_symbol TEXT NOT NULL COLLATE NOCASE,
            PRIMARY KEY (instrument_listing_id, yahoo_symbol)
        )
        """
    )


def _instrument_reference_table_is_new(connection: sqlite3.Connection) -> bool:
    return connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'instrument_reference'"
    ).fetchone() is None


def _seed_instrument_references(connection: sqlite3.Connection) -> None:
    """Set known reference symbols for the specific known portfolio listings."""
    for ticker, exchange, yahoo_symbol in (
        ("IB1T", "XETRA", "BTC-USD"),
        ("SMH", "MIL", "SMH"),
    ):
        connection.execute(
            """
            INSERT OR IGNORE INTO instrument_reference (instrument_listing_id, yahoo_symbol)
            SELECT instrument_listing_id, ?
            FROM instrument_listing
            WHERE ticker = ? COLLATE NOCASE
              AND exchange = ? COLLATE NOCASE
            """,
            (yahoo_symbol, ticker, exchange),
        )


def _seed_instrument_listings_from_trades(connection: sqlite3.Connection) -> None:
    trades_exists = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'trades'"
    ).fetchone()
    if not trades_exists:
        return
    columns = {row[1] for row in connection.execute("PRAGMA table_info(trades)")}
    if not {"isin", "ticker", "name"}.issubset(columns):
        return
    connection.execute(
        """
        INSERT INTO instrument_listing (isin, ticker, exchange, name)
        SELECT isin, ticker, '', MIN(name)
        FROM trades
        GROUP BY isin COLLATE NOCASE, ticker COLLATE NOCASE
        ON CONFLICT (isin, ticker, exchange) DO NOTHING
        """
    )

def _create_clients_and_accounts_tables(connection: sqlite3.Connection) -> tuple[int, int]:
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS clients (
            client_id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL COLLATE NOCASE UNIQUE,
            is_demo INTEGER NOT NULL DEFAULT 0 CHECK (is_demo IN (0, 1))
        )
        """
    )
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS accounts (
            account_id INTEGER PRIMARY KEY AUTOINCREMENT,
            broker TEXT NOT NULL COLLATE NOCASE,
            external_account_id TEXT NOT NULL DEFAULT '' COLLATE NOCASE,
            name TEXT NOT NULL COLLATE NOCASE UNIQUE,
            base_currency TEXT NOT NULL DEFAULT 'EUR' COLLATE NOCASE
        )
        """
    )
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS account_holders (
            client_id INTEGER NOT NULL REFERENCES clients(client_id) ON DELETE CASCADE,
            account_id INTEGER NOT NULL REFERENCES accounts(account_id) ON DELETE CASCADE,
            role TEXT NOT NULL DEFAULT 'owner' CHECK (role IN ('owner', 'joint_holder')),
            PRIMARY KEY (client_id, account_id)
        )
        """
    )
    connection.execute(
        "INSERT OR IGNORE INTO clients (name, is_demo) VALUES (?, 0)",
        (DEFAULT_PORTFOLIO_NAME,),
    )
    default_client_id = connection.execute(
        "SELECT client_id FROM clients ORDER BY client_id LIMIT 1"
    ).fetchone()[0]

    connection.execute(
        """
        INSERT OR IGNORE INTO accounts (broker, external_account_id, name, base_currency)
        VALUES ('T212', '', 'T212', 'EUR')
        """
    )
    default_account_id = connection.execute(
        "SELECT account_id FROM accounts ORDER BY account_id LIMIT 1"
    ).fetchone()[0]

    connection.execute(
        """
        INSERT OR IGNORE INTO account_holders (client_id, account_id, role)
        VALUES (?, ?, 'owner')
        """,
        (default_client_id, default_account_id),
    )
    return default_client_id, default_account_id

def _initialize_schema(connection: sqlite3.Connection) -> int:
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS portfolios (
            portfolio_id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL COLLATE NOCASE UNIQUE
        )
        """
    )
    connection.execute(
        "INSERT OR IGNORE INTO portfolios (name) VALUES (?)",
        (DEFAULT_PORTFOLIO_NAME,),
    )
    default_portfolio_id = connection.execute(
        "SELECT portfolio_id FROM portfolios ORDER BY portfolio_id LIMIT 1"
    ).fetchone()[0]

    _, default_account_id = _create_clients_and_accounts_tables(connection)
    _create_instrument_listing_table(connection)
    _seed_instrument_listings_from_trades(connection)
    reference_table_is_new = _instrument_reference_table_is_new(connection)
    _create_instrument_reference_table(connection)
    if reference_table_is_new:
        _seed_instrument_references(connection)

    trades_exists = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'trades'"
    ).fetchone()
    if not trades_exists:
        _create_trades_table(connection)
    else:
        trade_columns = {
            row[1] for row in connection.execute("PRAGMA table_info(trades)")
        }
        if not {"portfolio_id", "instrument_listing_id"}.issubset(trade_columns):
            connection.execute("DROP INDEX IF EXISTS trades_by_isin_time")
            connection.execute("ALTER TABLE trades RENAME TO trades_before_listings")
            _create_trades_table(connection)
            old_portfolio = (
                "portfolio_id" if "portfolio_id" in trade_columns else "?"
            )
            listing_expression = (
                "instrument_listing_id"
                if "instrument_listing_id" in trade_columns
                else """(
                    SELECT instrument_listing_id
                    FROM instrument_listing
                    WHERE instrument_listing.isin = trades_before_listings.isin
                      AND instrument_listing.ticker = trades_before_listings.ticker
                      AND instrument_listing.exchange = ''
                )"""
            )
            select_columns = (
                "trade_id, executed_at, isin, ticker, name, shares, "
                f"price_per_share, total, {old_portfolio}, {listing_expression}"
            )
            connection.execute(
                f"""
                INSERT INTO trades (
                    trade_id, executed_at, isin, ticker, name, shares,
                    price_per_share, total, portfolio_id, instrument_listing_id
                )
                SELECT {select_columns}
                FROM trades_before_listings
                """,
                (default_portfolio_id,) if old_portfolio == "?" else (),
            )
            connection.execute("DROP TABLE trades_before_listings")

    _migrate_trades_columns(connection, default_account_id)
    _migrate_cash_table(connection, default_portfolio_id, default_account_id)

    connection.execute(
        "CREATE INDEX IF NOT EXISTS trades_by_isin_time ON trades (isin, executed_at)"
    )
    # connection.execute(
    #     """
    #     CREATE TABLE IF NOT EXISTS portfolio_cash_transactions (
    #         transaction_id TEXT PRIMARY KEY,
    #         portfolio_id INTEGER NOT NULL REFERENCES portfolios(portfolio_id),
    #         occurred_at TEXT NOT NULL,
    #         action TEXT NOT NULL CHECK (
    #             action IN ('deposit', 'withdrawal', 'dividend', 'interest')
    #         ),
    #         amount TEXT NOT NULL,
    #         currency TEXT NOT NULL,
    #         notes TEXT NOT NULL
    #     )
    #     """
    # )
    connection.execute(
        """
        CREATE INDEX IF NOT EXISTS cash_transactions_by_portfolio_time
        ON portfolio_cash_transactions (portfolio_id, occurred_at)
        """
    )
    return default_portfolio_id

def import_csv_files(
    csv_paths: Iterable[str | Path],
    database_path: str | Path = DEFAULT_DATABASE_PATH,
    input_fn: Callable[[str], str] | None = None,
    output_fn: Callable[[str], None] = print,
) -> tuple[int, int]:
    """Compatibility wrapper delegating T212 CSV imports to importers.py."""
    from importers import T212CsvImporter, persist_import_batch

    importer = T212CsvImporter()
    total_inserted = 0
    total_duplicates = 0
    for csv_path in csv_paths:
        batch = importer.parse(Path(csv_path))
        ins, dup = persist_import_batch(
            batch=batch,
            broker="T212",
            account_name="T212",
            database_path=database_path,
            input_fn=input_fn,
            output_fn=output_fn,
        )
        total_inserted += ins
        total_duplicates += dup
    return total_inserted, total_duplicates

def _find_or_create_instrument_listing(
    connection: sqlite3.Connection,
    trade: Trade,
    input_fn: Callable[[str], str] | None,
    output_fn: Callable[[str], None],
) -> int:
    listing_totals = _get_instrument_listing_totals(connection, trade)
    if listing_totals:
        return _select_instrument_listing(
            listing_totals, trade, input_fn, output_fn
        )

    read_input = input_fn or input
    output_fn(
        f"Unknown instrument listing: ISIN={trade.isin}, ticker={trade.ticker}"
    )
    exchange = _read_listing_value(read_input, "Exchange: ")
    while not exchange:
        output_fn("Exchange is required for a new instrument listing.")
        exchange = _read_listing_value(read_input, "Exchange: ")
    name = _read_listing_value(read_input, "Name (blank allowed): ")
    ter = _read_optional_decimal(read_input, "TER (blank allowed): ", trade)
    ytm = _read_optional_decimal(read_input, "YTM (blank allowed): ", trade)
    duration = _read_optional_decimal(
        read_input, "Duration (blank allowed): ", trade
    )
    try:
        connection.execute(
            """
            INSERT INTO instrument_listing (
                isin, ticker, exchange, name, ter, ytm, duration
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (isin, ticker, exchange) DO NOTHING
            """,
            (trade.isin, trade.ticker, exchange, name, ter, ytm, duration),
        )
    except sqlite3.IntegrityError as error:
        raise ValueError(
            f"Unable to create instrument listing for {trade.isin} / {trade.ticker}: "
            f"{error}"
        ) from error
    row = connection.execute(
        """
        SELECT instrument_listing_id
        FROM instrument_listing
        WHERE isin = ? AND ticker = ? AND exchange = ?
        """,
        (trade.isin, trade.ticker, exchange),
    ).fetchone()
    if row is None:
        raise RuntimeError(
            f"Instrument listing was not created for {trade.isin} / {trade.ticker}"
        )
    return row[0]


def _get_instrument_listing_totals(
    connection: sqlite3.Connection,
    trade: Trade,
) -> dict[int, tuple[str, str, Decimal]]:
    rows = connection.execute(
        """
        SELECT listings.instrument_listing_id, listings.exchange, listings.name,
               trades.shares
        FROM instrument_listing AS listings
        LEFT JOIN trades
          ON trades.instrument_listing_id = listings.instrument_listing_id
         AND trades.portfolio_id = (
             SELECT portfolio_id FROM portfolios ORDER BY portfolio_id LIMIT 1
         )
        WHERE listings.isin = ? AND listings.ticker = ?
        ORDER BY listings.instrument_listing_id
        """,
        (trade.isin, trade.ticker),
    ).fetchall()
    listing_totals: dict[int, tuple[str, str, Decimal]] = {}
    for listing_id, exchange, name, shares in rows:
        if listing_id not in listing_totals:
            listing_totals[listing_id] = (exchange, name, Decimal(0))
        if shares is not None:
            current_exchange, current_name, total_shares = listing_totals[listing_id]
            listing_totals[listing_id] = (
                current_exchange,
                current_name,
                total_shares + Decimal(shares),
            )
    return listing_totals


def _select_instrument_listing(
    listing_totals: dict[int, tuple[str, str, Decimal]],
    trade: Trade,
    input_fn: Callable[[str], str] | None,
    output_fn: Callable[[str], None],
) -> int:
    if len(listing_totals) == 1:
        return next(iter(listing_totals))

    held_listing_ids = [
        listing_id
        for listing_id, (_, _, shares) in listing_totals.items()
        if shares > 0
    ]
    if len(held_listing_ids) == 1:
        return held_listing_ids[0]

    read_input = input_fn or input
    output_fn(f"Multiple instrument listings match {trade.isin} / {trade.ticker}.")
    for exchange, name, _ in listing_totals.values():
        output_fn(f"{exchange or '(blank exchange)'}: {name}")
    listing_id_by_exchange = {
        exchange.casefold(): listing_id
        for listing_id, (exchange, _, _) in listing_totals.items()
    }
    while True:
        exchange = _read_listing_value(
            read_input, "Exchange to use (enter one of the listed exchanges): "
        )
        listing_id = listing_id_by_exchange.get(exchange.casefold())
        if listing_id is not None:
            return listing_id
        output_fn("Exchange must match one of the listed exchanges.")


def _read_listing_value(
    input_fn: Callable[[str], str], prompt: str
) -> str:
    try:
        return input_fn(prompt).strip()
    except EOFError as error:
        raise ValueError("Input ended while collecting instrument listing metadata") from error


def _read_optional_decimal(
    input_fn: Callable[[str], str], prompt: str, trade: Trade
) -> str | None:
    value = _read_listing_value(input_fn, prompt)
    if not value:
        return None
    try:
        number = Decimal(value)
    except InvalidOperation as error:
        raise ValueError(
            f"Invalid numeric metadata {value!r} for {trade.isin} / {trade.ticker}"
        ) from error
    if not number.is_finite():
        raise ValueError(
            f"Metadata must be finite for {trade.isin} / {trade.ticker}"
        )
    return format(number, "f")


def get_trades(
    isin: str, database_path: str | Path = DEFAULT_DATABASE_PATH
) -> list[Trade]:
    return _get_trades("isin", isin, database_path)


def get_trades_by_ticker(
    ticker: str, database_path: str | Path = DEFAULT_DATABASE_PATH
) -> list[Trade]:
    return _get_trades("ticker", ticker, database_path)


def get_latest_trades_by_ticker(
    ticker: str,
    limit: int,
    database_path: str | Path = DEFAULT_DATABASE_PATH,
) -> list[Trade]:
    if limit <= 0:
        raise ValueError("limit must be greater than zero")
    return _get_trades("ticker", ticker, database_path, limit=limit, descending=True)


def get_trades_since(
    start: datetime,
    tickers: Iterable[str] | None = None,
    database_path: str | Path = DEFAULT_DATABASE_PATH,
) -> list[Trade]:
    if start.tzinfo is None or start.utcoffset() is None:
        raise ValueError("start must include a timezone")
    if tickers is None:
        where_tickers = ""
        parameters: tuple[str, ...] = (start.astimezone(timezone.utc).isoformat(),)
    else:
        ticker_list = tuple(tickers)
        if not ticker_list:
            return []
        placeholders = ", ".join("?" for _ in ticker_list)
        where_tickers = f" AND ticker IN ({placeholders})"
        parameters = (
            start.astimezone(timezone.utc).isoformat(),
            *ticker_list,
        )

    database_path = Path(database_path)
    if not database_path.exists():
        return []

    with sqlite3.connect(database_path) as connection:
        rows = connection.execute(
            f"""
            SELECT trade_id, executed_at, isin, ticker, name, shares, price_per_share, total
            FROM trades
            WHERE executed_at >= ?{where_tickers}
            ORDER BY ticker, executed_at DESC, trade_id DESC
            """,
            parameters,
        ).fetchall()
    return [_trade_from_row(row) for row in rows]


def _get_trades(
    column: Literal["isin", "ticker"],
    value: str,
    database_path: str | Path,
    limit: int | None = None,
    descending: bool = False,
) -> list[Trade]:
    database_path = Path(database_path)
    if not database_path.exists():
        return []

    order = "DESC" if descending else "ASC"
    limit_clause = " LIMIT ?" if limit is not None else ""
    parameters: tuple[str | int, ...]
    parameters = (value, limit) if limit is not None else (value,)
    with sqlite3.connect(database_path) as connection:
        rows = connection.execute(
            f"""
            SELECT trade_id, executed_at, isin, ticker, name, shares, price_per_share, total
            FROM trades
            WHERE {column} = ?
            ORDER BY executed_at {order}, trade_id {order}{limit_clause}
            """,
            parameters,
        ).fetchall()
    return [_trade_from_row(row) for row in rows]


def _trade_from_row(row: tuple[str, ...]) -> Trade:
    trade_id, executed_at, isin, ticker, name, shares, price_per_share, total = row
    return Trade(
        trade_id=trade_id,
        executed_at=datetime.fromisoformat(executed_at),
        isin=isin,
        ticker=ticker,
        name=name,
        shares=Decimal(shares),
        price_per_share=Decimal(price_per_share),
        total=Decimal(total),
    )


def get_trade_isins(database_path: str | Path = DEFAULT_DATABASE_PATH) -> list[str]:
    database_path = Path(database_path)
    if not database_path.exists():
        return []

    with sqlite3.connect(database_path) as connection:
        rows = connection.execute(
            "SELECT DISTINCT isin FROM trades ORDER BY isin"
        ).fetchall()
    return [isin for (isin,) in rows]


def get_trade_tickers(database_path: str | Path = DEFAULT_DATABASE_PATH) -> list[str]:
    database_path = Path(database_path)
    if not database_path.exists():
        return []

    with sqlite3.connect(database_path) as connection:
        rows = connection.execute(
            "SELECT DISTINCT ticker FROM trades ORDER BY ticker"
        ).fetchall()
    return [ticker for (ticker,) in rows]


def get_instrument_listing_exchanges(
    database_path: str | Path = DEFAULT_DATABASE_PATH,
) -> dict[str, set[str]]:
    database_path = Path(database_path)
    if not database_path.exists():
        return {}

    with sqlite3.connect(database_path) as connection:
        table_exists = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'instrument_listing'"
        ).fetchone()
        if table_exists is None:
            return {}
        rows = connection.execute(
            "SELECT ticker, exchange FROM instrument_listing"
        ).fetchall()
    exchanges_by_ticker: dict[str, set[str]] = {}
    for ticker, exchange in rows:
        exchanges_by_ticker.setdefault(ticker.casefold(), set()).add(
            exchange.strip().upper()
        )
    return exchanges_by_ticker


def get_instrument_references(
    database_path: str | Path = DEFAULT_DATABASE_PATH,
) -> dict[tuple[str, str], tuple[str, ...]]:
    """Return Yahoo reference symbols keyed by (ticker, exchange)."""
    database_path = Path(database_path)
    if not database_path.exists():
        return {}
    with _connect_database(database_path) as connection:
        _create_instrument_listing_table(connection)
        _seed_instrument_listings_from_trades(connection)
        reference_table_is_new = _instrument_reference_table_is_new(connection)
        _create_instrument_reference_table(connection)
        if reference_table_is_new:
            _seed_instrument_references(connection)
        rows = connection.execute(
            """
            SELECT listings.ticker, listings.exchange, refs.yahoo_symbol
            FROM instrument_reference AS refs
            JOIN instrument_listing AS listings USING (instrument_listing_id)
            ORDER BY listings.ticker, listings.exchange, refs.yahoo_symbol
            """
        ).fetchall()
    references: dict[tuple[str, str], list[str]] = {}
    for ticker, exchange, symbol in rows:
        key = (ticker.casefold(), exchange.strip().upper())
        references.setdefault(key, []).append(symbol)
    return {key: tuple(symbols) for key, symbols in references.items()}


def get_instrument_listings(
    database_path: str | Path = DEFAULT_DATABASE_PATH,
) -> tuple[InstrumentListing, ...]:
    database_path = Path(database_path)
    if not database_path.exists():
        return ()
    with sqlite3.connect(database_path) as connection:
        rows = connection.execute(
            """
            SELECT instrument_listing_id, isin, ticker, exchange, name
            FROM instrument_listing
            ORDER BY ticker COLLATE NOCASE, exchange COLLATE NOCASE, instrument_listing_id
            """
        ).fetchall()
    return tuple(InstrumentListing(*row) for row in rows)


def add_instrument_reference(
    instrument_listing_id: int,
    yahoo_symbol: str,
    database_path: str | Path = DEFAULT_DATABASE_PATH,
) -> bool:
    with _connect_database(database_path) as connection:
        _create_instrument_reference_table(connection)
        cursor = connection.execute(
            """
            INSERT OR IGNORE INTO instrument_reference (instrument_listing_id, yahoo_symbol)
            VALUES (?, ?)
            """,
            (instrument_listing_id, yahoo_symbol.strip().upper()),
        )
    return cursor.rowcount > 0


def remove_instrument_reference(
    instrument_listing_id: int,
    yahoo_symbol: str,
    database_path: str | Path = DEFAULT_DATABASE_PATH,
) -> bool:
    with _connect_database(database_path) as connection:
        cursor = connection.execute(
            """
            DELETE FROM instrument_reference
            WHERE instrument_listing_id = ? AND yahoo_symbol = ? COLLATE NOCASE
            """,
            (instrument_listing_id, yahoo_symbol.strip()),
        )
    return cursor.rowcount > 0

def list_accounts(
    database_path: str | Path = DEFAULT_DATABASE_PATH,
    include_demo: bool = False,
) -> tuple[AccountSummary, ...]:
    database_path = Path(database_path)
    if not database_path.exists():
        return ()
    with sqlite3.connect(database_path) as connection:
        tables = {r[0] for r in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not {"accounts", "clients", "account_holders"}.issubset(tables):
            return ()
        where_demo = "" if include_demo else "WHERE c.is_demo = 0"
        rows = connection.execute(
            f"""
            SELECT DISTINCT a.account_id, a.broker, a.name, a.external_account_id
            FROM accounts a
            JOIN account_holders ah ON ah.account_id = a.account_id
            JOIN clients c ON c.client_id = ah.client_id
            {where_demo}
            ORDER BY a.account_id
            """
        ).fetchall()
    return tuple(AccountSummary(*r) for r in rows)

def _resolve_filtered_account_ids(
    connection: sqlite3.Connection,
    client_name: str | None,
    account_name: str | None,
    include_demo: bool,
) -> set[int] | None:
    tables = {r[0] for r in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not {"accounts", "clients", "account_holders"}.issubset(tables):
        return None

    clauses: list[str] = []
    params: list[str] = []
    if client_name:
        clauses.append("c.name = ? COLLATE NOCASE")
        params.append(client_name.strip())
    elif not include_demo:
        clauses.append("c.is_demo = 0")

    if account_name:
        clauses.append("(a.name = ? COLLATE NOCASE OR a.broker = ? COLLATE NOCASE)")
        acc_clean = account_name.strip()
        params.extend([acc_clean, acc_clean])

    where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    rows = connection.execute(
        f"""
        SELECT DISTINCT a.account_id
        FROM accounts a
        JOIN account_holders ah ON ah.account_id = a.account_id
        JOIN clients c ON c.client_id = ah.client_id
        {where_sql}
        """,
        params,
    ).fetchall()
    return {r[0] for r in rows}


def get_portfolio_snapshot(
    database_path: str | Path = DEFAULT_DATABASE_PATH,
    client_name: str | None = None,
    account_name: str | None = None,
    include_demo: bool = False,
) -> PortfolioSnapshot:
    zero = Decimal(0)
    empty_snapshot = PortfolioSnapshot(None, zero, zero, zero, (), zero)
    database_path = Path(database_path)
    if not database_path.exists():
        return empty_snapshot

    with sqlite3.connect(database_path) as connection:
        tables = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        if not {"portfolios", "trades"}.issubset(tables):
            return empty_snapshot

        portfolio_row = connection.execute(
            "SELECT portfolio_id FROM portfolios ORDER BY portfolio_id LIMIT 1"
        ).fetchone()
        if portfolio_row is None:
            return empty_snapshot
        portfolio_id = portfolio_row[0]

        allowed_accounts = _resolve_filtered_account_ids(
            connection, client_name, account_name, include_demo
        )
        if allowed_accounts is not None and not allowed_accounts:
            return PortfolioSnapshot(portfolio_id, zero, zero, zero, (), zero)

        trade_cols = {r[1] for r in connection.execute("PRAGMA table_info(trades)")}
        has_ext_trades = {"action", "commission_eur", "account_id"}.issubset(trade_cols)

        acc_filter_sql = ""
        acc_params: list[int] = []
        if allowed_accounts is not None and "account_id" in trade_cols:
            placeholders = ", ".join("?" for _ in allowed_accounts)
            acc_filter_sql = f" AND trades.account_id IN ({placeholders})"
            acc_params = sorted(allowed_accounts)

        select_cols = (
            "trades.isin, trades.ticker, trades.name, trades.shares, trades.total, "
            "instrument_listing.exchange, trades.action, trades.commission_eur, trades.currency"
            if has_ext_trades
            else "trades.isin, trades.ticker, trades.name, trades.shares, trades.total, "
                 "instrument_listing.exchange, 'trade', '0', 'EUR'"
        )
        trade_rows = connection.execute(
            f"""
            SELECT {select_cols}
            FROM trades
            JOIN instrument_listing
              ON trades.instrument_listing_id = instrument_listing.instrument_listing_id
            WHERE trades.portfolio_id = ?{acc_filter_sql}
            ORDER BY executed_at, trade_id
            """,
            [portfolio_id, *acc_params],
        ).fetchall()

        cash_rows = []
        if "portfolio_cash_transactions" in tables:
            cash_cols = {r[1] for r in connection.execute("PRAGMA table_info(portfolio_cash_transactions)")}
            has_ext_cash = {"amount_eur", "fee_eur", "account_id"}.issubset(cash_cols)
            cash_acc_sql = ""
            cash_params: list[int] = []
            if allowed_accounts is not None and "account_id" in cash_cols:
                placeholders = ", ".join("?" for _ in allowed_accounts)
                cash_acc_sql = f" AND account_id IN ({placeholders})"
                cash_params = sorted(allowed_accounts)

            cash_sel = "action, amount_eur, fee_eur" if has_ext_cash else "action, amount, '0'"
            cash_rows = connection.execute(
                f"""
                SELECT {cash_sel}
                FROM portfolio_cash_transactions
                WHERE portfolio_id = ?{cash_acc_sql}
                """,
                [portfolio_id, *cash_params],
            ).fetchall()

    totals_by_key: dict[tuple[str, str], list[Decimal]] = {}
    meta_by_key: dict[tuple[str, str], tuple[str, str, str]] = {}
    invested = zero
    withdrawn = zero
    commissions = zero

    for action, amount_value, fee_value in cash_rows:
        amount = Decimal(amount_value)
        fee = Decimal(fee_value or "0")
        commissions += fee
        if action == "deposit":
            invested += amount
        elif action == "withdrawal":
            invested -= amount
            withdrawn += amount
        elif action in {"dividend", "interest"}:
            invested += amount
        elif action == "fx_conversion":
            invested -= fee

    cash = invested
    for isin, ticker, name, shares_value, total_value, exchange, t_action, comm_eur_val, curr_val in trade_rows:
        shares = Decimal(shares_value)
        total = Decimal(total_value)
        comm_eur = Decimal(comm_eur_val or "0")
        commissions += comm_eur

        key = (isin.strip().upper(), (curr_val or "EUR").strip().upper())
        if key not in totals_by_key:
            totals_by_key[key] = [zero, zero]
        totals_by_key[key][0] += shares
        totals_by_key[key][1] += total if shares > 0 else -total

        # Последният входящ листинг (покупка или transfer_in) става водещ за оценка и показване
        if shares > 0 or key not in meta_by_key:
            prev_ticker, prev_name, prev_exch = meta_by_key.get(key, (ticker, name, ""))
            meta_by_key[key] = (
                ticker or prev_ticker,
                name or prev_name,
                exchange or prev_exch,
            )

        if t_action not in ("transfer_in", "transfer_out"):
            cash += total if shares < 0 else -total

    positions = tuple(
        PortfolioPosition(
            isin=isin,
            ticker=meta_by_key[(isin, curr)][0],
            name=meta_by_key[(isin, curr)][1],
            shares=shares_and_invested[0],
            invested=shares_and_invested[1],
            exchange=meta_by_key[(isin, curr)][2],
            currency=curr,
        )
        for (isin, curr), shares_and_invested in sorted(
            totals_by_key.items(), key=lambda item: meta_by_key[item[0]][0].casefold()
        )
        if shares_and_invested[0] > 0
    )
    return PortfolioSnapshot(portfolio_id, invested, withdrawn, cash, positions, commissions)
