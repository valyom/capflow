from __future__ import annotations

import csv 
import sqlite3 
import warnings
 
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Callable, Protocol
 
from trade_store import (
    DEFAULT_DATABASE_PATH,
    CashTransaction,
    Trade,
    _connect_database,
    _find_or_create_instrument_listing,
    _initialize_schema,
)

T212_REQUIRED_COLUMNS = {
    "Action",
    "Time (UTC)",
    "ISIN",
    "Ticker",
    "Name",
    "ID",
    "No. of shares",
    "Price / share",
    "Currency (Price / share)",
    "Exchange rate",
    "Total",
    "Currency (Total)",
}
T212_IMPORT_COLUMNS = {"Action", "Time (UTC)", "ID", "Total", "Currency (Total)"}
@dataclass(frozen=True)
class NormalizedTrade:
    trade_id: str
    executed_at: datetime
    isin: str
    ticker: str
    name: str
    shares: Decimal
    price_per_share: Decimal
    currency: str
    fx_rate_to_base: Decimal
    commission: Decimal
    commission_eur: Decimal
    total_eur: Decimal
    action: str = "trade"
    exchange_hint: str = ""


@dataclass(frozen=True)
class NormalizedCashTx:
    transaction_id: str
    occurred_at: datetime
    action: str
    amount: Decimal
    currency: str
    fx_rate_to_base: Decimal
    amount_eur: Decimal
    fee_eur: Decimal = Decimal("0")
    notes: str = ""


@dataclass
class ImportBatch:
    trades: list[NormalizedTrade] = field(default_factory=list)
    cash_transactions: list[NormalizedCashTx] = field(default_factory=list)


class BrokerImporter(Protocol):
    broker_code: str

    def parse(self, source: str | Path | None = None) -> ImportBatch:
        ...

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


def _parse_t212_trade(row: dict[str, str | None], action: str, line_number: int) -> Trade:
    if (row["Currency (Price / share)"] or "").strip().upper() != "EUR":
        raise ValueError(f"CSV line {line_number}: price currency must be EUR")
    if (row["Currency (Total)"] or "").strip().upper() != "EUR":
        raise ValueError(f"CSV line {line_number}: total currency must be EUR")

    executed_at = _parse_timestamp(row["Time (UTC)"], line_number)
    quantity = _decimal(row["No. of shares"], "No. of shares", line_number)
    price = _decimal(row["Price / share"], "Price / share", line_number)
    total = _decimal(row["Total"], "Total", line_number)
    if quantity <= 0 or price <= 0 or total <= 0:
        raise ValueError(f"CSV line {line_number}: shares, price, and total must be positive")

    trade_id = (row["ID"] or "").strip()
    isin = (row["ISIN"] or "").strip()
    ticker = (row["Ticker"] or "").strip()
    name = (row["Name"] or "").strip()
    if not all((trade_id, isin, ticker, name)):
        raise ValueError(f"CSV line {line_number}: ID, ISIN, Ticker, and Name are required")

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


def _read_t212_csv(csv_path: Path) -> tuple[list[Trade], list[CashTransaction]]:
    trades: list[Trade] = []
    transactions: list[CashTransaction] = []
    with csv_path.open(encoding="utf-8-sig", newline="") as source:
        reader = csv.DictReader(source)
        if reader.fieldnames is None:
            raise ValueError(f"{csv_path}: CSV is empty")
        missing_columns = T212_IMPORT_COLUMNS.difference(reader.fieldnames)
        if missing_columns:
            raise ValueError(f"{csv_path}: missing required columns: {', '.join(sorted(missing_columns))}")

        for line_number, row in enumerate(reader, start=2):
            if None in row:
                warnings.warn(f"{csv_path}: CSV line {line_number}: skipped row with extra values", UserWarning, stacklevel=2)
                continue

            action_value = (row["Action"] or "").strip()
            trade_action = action_value.rsplit(" ", maxsplit=1)[-1].casefold()
            if trade_action in {"buy", "sell"}:
                missing_trade_columns = T212_REQUIRED_COLUMNS.difference(reader.fieldnames)
                if missing_trade_columns:
                    warnings.warn(
                        f"{csv_path}: CSV line {line_number}: trade row is missing columns: {', '.join(sorted(missing_trade_columns))}",
                        UserWarning,
                        stacklevel=2,
                    )
                    continue
                try:
                    trades.append(_parse_t212_trade(row, trade_action, line_number))
                except ValueError as error:
                    warnings.warn(f"{csv_path}: {error}", UserWarning, stacklevel=2)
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
                warnings.warn(f"{csv_path}: CSV line {line_number}: skipped unsupported action {row['Action']!r}", UserWarning, stacklevel=2)
                continue

            try:
                currency = (row["Currency (Total)"] or "").strip().upper()
                if currency != "EUR":
                    raise ValueError(f"CSV line {line_number}: transaction currency must be EUR")
                amount = _decimal(row["Total"], "Total", line_number)
                if amount <= 0:
                    raise ValueError(f"CSV line {line_number}: transaction amount must be positive")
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
                warnings.warn(f"{csv_path}: {error}", UserWarning, stacklevel=2)
    return trades, transactions

class T212CsvImporter:
    broker_code = "T212"

    def parse(self, source: str | Path | None = None) -> ImportBatch:
        if source is None:
            raise ValueError("T212CsvImporter requires a CSV file path.")
        raw_trades, raw_cash = _read_t212_csv(Path(source))
        norm_trades = [
            NormalizedTrade(
                trade_id=t.trade_id,
                executed_at=t.executed_at,
                isin=t.isin,
                ticker=t.ticker,
                name=t.name,
                shares=t.shares,
                price_per_share=t.price_per_share,
                currency="EUR",
                fx_rate_to_base=Decimal("1"),
                commission=Decimal("0"),
                commission_eur=Decimal("0"),
                total_eur=t.total,
                action="trade",
            )
            for t in raw_trades
        ]
        norm_cash = [
            NormalizedCashTx(
                transaction_id=c.transaction_id,
                occurred_at=c.occurred_at,
                action=c.action,
                amount=c.amount,
                currency=c.currency,
                fx_rate_to_base=Decimal("1"),
                amount_eur=c.amount,
                fee_eur=Decimal("0"),
                notes=c.notes,
            )
            for c in raw_cash
        ]
        return ImportBatch(trades=norm_trades, cash_transactions=norm_cash)

class IbkrFlexImporter:
    broker_code = "IBKR"

    def __init__(self, flex_cfg_path: str | Path | None = None, profile_name: str | None = None):
        from ibkr_flex import DEFAULT_FLEX_CFG_PATH
        self.flex_cfg_path = Path(flex_cfg_path) if flex_cfg_path else DEFAULT_FLEX_CFG_PATH
        self.profile_name = profile_name

    def parse(self, source: str | Path | None = None) -> ImportBatch:
        from ibkr_flex import load_flex_statement

        stmt = load_flex_statement(
            source=source,
            cfg_path=self.flex_cfg_path,
            env="real",
            profile_name=self.profile_name,
        )
        batch = ImportBatch()
        exch_map = {"IBIS": "XETRA", "IBIS2": "XETRA", "BVME": "MIL", "BVME.ETF": "MIL", "SBF": "PA"}

        for t in stmt.trades:
            comm = abs(t.commission)
            comm_eur = (comm * t.fx_rate_to_base).quantize(Decimal("0.0001"))

            if "." in t.symbol and set(t.symbol.split(".")).issubset({"EUR", "USD"}):
                gross_eur = abs(t.quantity) if t.symbol.startswith("EUR") else abs(t.quantity * t.price * t.fx_rate_to_base)
                batch.cash_transactions.append(
                    NormalizedCashTx(
                        transaction_id=f"IBKR_FX_{t.exec_id}",
                        occurred_at=t.executed_at,
                        action="fx_conversion",
                        amount=gross_eur.quantize(Decimal("0.01")),
                        currency="EUR",
                        fx_rate_to_base=t.fx_rate_to_base,
                        amount_eur=gross_eur.quantize(Decimal("0.01")),
                        fee_eur=comm_eur.quantize(Decimal("0.01")),
                        notes=f"FX {t.symbol} @ {t.price}",
                    )
                )
                continue

            if t.quantity == 0 or t.price <= 0:
                continue

            gross_eur = abs(t.quantity) * t.price * t.fx_rate_to_base
            total_eur = (gross_eur + comm_eur if t.quantity > 0 else gross_eur - comm_eur).quantize(Decimal("0.0001"))

            batch.trades.append(
                NormalizedTrade(
                    trade_id=f"IBKR_{t.exec_id}",
                    executed_at=t.executed_at,
                    isin=t.isin,
                    ticker=t.symbol,
                    name=t.description,
                    shares=t.quantity,
                    price_per_share=t.price,
                    currency=t.currency,
                    fx_rate_to_base=t.fx_rate_to_base,
                    commission=comm,
                    commission_eur=comm_eur,
                    total_eur=total_eur,
                    action="trade",
                    exchange_hint=exch_map.get(t.exchange, t.exchange),
                )
            )

        cash_type_map = {
            "Deposits/Withdrawals": "deposit",
            "Dividends": "dividend",
            "Payment In Lieu Of Dividends": "dividend",
            "Broker Interest Paid": "interest",
            "Broker Interest Received": "interest",
        }
        for c in stmt.cash_transactions:
            mapped_action = cash_type_map.get(c.tx_type)
            if not mapped_action or c.amount == 0:
                continue
            if mapped_action == "deposit" and c.amount < 0:
                mapped_action = "withdrawal"
            amt_abs = abs(c.amount)
            amt_eur = (amt_abs * c.fx_rate_to_base).quantize(Decimal("0.01"))
            batch.cash_transactions.append(
                NormalizedCashTx(
                    transaction_id=f"IBKR_CASH_{c.transaction_id}",
                    occurred_at=c.executed_at,
                    action=mapped_action,
                    amount=amt_abs.quantize(Decimal("0.01")),
                    currency=c.currency,
                    fx_rate_to_base=c.fx_rate_to_base,
                    amount_eur=amt_eur,
                    fee_eur=Decimal("0"),
                    notes=c.description,
                )
            )
        return batch


def ensure_account(
    connection: sqlite3.Connection,
    broker: str,
    account_name: str,
    external_account_id: str = "",
    client_names: tuple[str, ...] = ("Default",),
) -> int:
    row = connection.execute(
        "SELECT account_id FROM accounts WHERE name = ? COLLATE NOCASE",
        (account_name,),
    ).fetchone()
    if row:
        account_id = row[0]
    else:
        cur = connection.execute(
            "INSERT INTO accounts (broker, external_account_id, name, base_currency) VALUES (?, ?, ?, 'EUR')",
            (broker.upper(), external_account_id, account_name),
        )
        account_id = cur.lastrowid

    for idx, cname in enumerate(client_names):
        connection.execute("INSERT OR IGNORE INTO clients (name, is_demo) VALUES (?, 0)", (cname,))
        cid = connection.execute("SELECT client_id FROM clients WHERE name = ? COLLATE NOCASE", (cname,)).fetchone()[0]
        role = "owner" if idx == 0 else "joint_holder"
        connection.execute(
            "INSERT OR IGNORE INTO account_holders (client_id, account_id, role) VALUES (?, ?, ?)",
            (cid, account_id, role),
        )
    return account_id


def persist_import_batch(
    batch: ImportBatch,
    broker: str,
    account_name: str,
    external_account_id: str = "",
    client_names: tuple[str, ...] = ("Default",),
    database_path: str | Path = DEFAULT_DATABASE_PATH,
    input_fn: Callable[[str], str] | None = None,
    output_fn: Callable[[str], None] = print,
) -> tuple[int, int]:
    with _connect_database(Path(database_path)) as connection:
        default_portfolio_id = _initialize_schema(connection)
        account_id = ensure_account(connection, broker, account_name, external_account_id, client_names)

        inserted = 0
        total_items = len(batch.trades) + len(batch.cash_transactions)

        for t in batch.trades:
            legacy_trade = Trade(t.trade_id, t.executed_at, t.isin, t.ticker, t.name, t.shares, t.price_per_share, t.total_eur)
            listing_id = _find_or_create_instrument_listing(connection, legacy_trade, input_fn, output_fn)
            res = connection.execute(
                """
                INSERT INTO trades (
                    trade_id, executed_at, isin, ticker, name, action, shares, price_per_share,
                    currency, fx_rate_to_base, commission, commission_eur, total,
                    portfolio_id, account_id, instrument_listing_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(trade_id) DO NOTHING
                """,
                (
                    t.trade_id, t.executed_at.isoformat(), t.isin, t.ticker, t.name, t.action,
                    format(t.shares, "f"), format(t.price_per_share, "f"), t.currency,
                    format(t.fx_rate_to_base, "f"), format(t.commission, "f"), format(t.commission_eur, "f"),
                    format(t.total_eur, "f"), default_portfolio_id, account_id, listing_id,
                ),
            )
            inserted += res.rowcount

        for c in batch.cash_transactions:
            res = connection.execute(
                """
                INSERT INTO portfolio_cash_transactions (
                    transaction_id, portfolio_id, account_id, occurred_at, action,
                    amount, currency, fx_rate_to_base, amount_eur, fee_eur, notes
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(transaction_id) DO NOTHING
                """,
                (
                    c.transaction_id, default_portfolio_id, account_id, c.occurred_at.isoformat(),
                    c.action, format(c.amount, "f"), c.currency, format(c.fx_rate_to_base, "f"),
                    format(c.amount_eur, "f"), format(c.fee_eur, "f"), c.notes,
                ),
            )
            inserted += res.rowcount

    return inserted, total_items - inserted

def record_fop_transfer(
    identifier: str,
    shares: Decimal,
    from_account: str = "T212",
    to_account: str = "IBKR_JOINT",
    currency: str = "EUR",
    to_ticker: str | None = None,
    to_exchange: str | None = None,
    executed_at: datetime | None = None,
    database_path: str | Path = DEFAULT_DATABASE_PATH,
) -> None:
    """Записва FOP трансфер по (ISIN, валута), допускайки различен тикер/борса при получателя."""
    if shares <= 0:
        raise ValueError("Transfer shares must be positive.")
    dt = executed_at or datetime.now(timezone.utc)
    ident = identifier.strip().upper()
    curr = currency.strip().upper()

    with _connect_database(Path(database_path)) as conn:
        default_portfolio_id = _initialize_schema(conn)
        src_row = conn.execute("SELECT account_id FROM accounts WHERE name = ? COLLATE NOCASE", (from_account,)).fetchone()
        dst_row = conn.execute("SELECT account_id FROM accounts WHERE name = ? COLLATE NOCASE", (to_account,)).fetchone()
        if not src_row or not dst_row:
            raise ValueError(f"Source ({from_account}) or destination ({to_account}) account not found.")
        src_id, dst_id = src_row[0], dst_row[0]

        rows = conn.execute(
            """
            SELECT isin, ticker, name, instrument_listing_id, shares, total
            FROM trades
            WHERE account_id = ? AND currency = ? COLLATE NOCASE
              AND (isin = ? COLLATE NOCASE OR ticker = ? COLLATE NOCASE)
            """,
            (src_id, curr, ident, ident),
        ).fetchall()
        if not rows:
            raise ValueError(f"No {curr} position found for {ident} in {from_account}.")

        distinct_isins = {r[0].strip().upper() for r in rows}
        if len(distinct_isins) > 1:
            raise ValueError(f"Ambiguous ticker {ident}; pass the exact ISIN ({', '.join(sorted(distinct_isins))}).")

        isin = next(iter(distinct_isins))
        all_isin_rows = conn.execute(
            """
            SELECT ticker, name, instrument_listing_id, shares, total
            FROM trades
            WHERE account_id = ? AND isin = ? COLLATE NOCASE AND currency = ? COLLATE NOCASE
            """,
            (src_id, isin, curr),
        ).fetchall()

        tot_shares = sum(Decimal(r[3]) for r in all_isin_rows)
        tot_cost = sum(Decimal(r[4]) if Decimal(r[3]) > 0 else -Decimal(r[4]) for r in all_isin_rows)
        if shares > tot_shares:
            raise ValueError(f"Cannot transfer {shares} shares of {isin} ({curr}); only {tot_shares} held in {from_account}.")

        src_ticker, name, src_listing_id = all_isin_rows[-1][0], all_isin_rows[-1][1], all_isin_rows[-1][2]
        dst_ticker = (to_ticker or src_ticker).strip().upper()
        dst_listing_id = src_listing_id

        if to_exchange or dst_ticker.casefold() != src_ticker.casefold():
            exch = (to_exchange or "").strip().upper()
            conn.execute(
                """
                INSERT INTO instrument_listing (isin, ticker, exchange, name)
                VALUES (?, ?, ?, ?)
                ON CONFLICT (isin, ticker, exchange) DO NOTHING
                """,
                (isin, dst_ticker, exch, name),
            )
            dst_listing_id = conn.execute(
                """
                SELECT instrument_listing_id FROM instrument_listing
                WHERE isin = ? COLLATE NOCASE AND ticker = ? COLLATE NOCASE AND exchange = ? COLLATE NOCASE
                """,
                (isin, dst_ticker, exch),
            ).fetchone()[0]

        avg_cost = (tot_cost / tot_shares).quantize(Decimal("0.0001"))
        transfer_cost = (avg_cost * shares).quantize(Decimal("0.0001"))
        stamp = dt.strftime("%Y%m%d%H%M%S")

        legs = (
            (src_id, "transfer_out", -shares, src_ticker, src_listing_id),
            (dst_id, "transfer_in", shares, dst_ticker, dst_listing_id),
        )
        for leg_idx, (acc_id, action, signed_qty, leg_ticker, leg_listing) in enumerate(legs, start=1):
            tid = f"FOP_{isin}_{stamp}_{leg_idx}"
            conn.execute(
                """
                INSERT INTO trades (
                    trade_id, executed_at, isin, ticker, name, action, shares, price_per_share,
                    currency, fx_rate_to_base, commission, commission_eur, total,
                    portfolio_id, account_id, instrument_listing_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, '1', '0', '0', ?, ?, ?, ?)
                """,
                (
                    tid, dt.isoformat(), isin, leg_ticker, name, action,
                    format(signed_qty, "f"), format(avg_cost, "f"), curr,
                    format(transfer_cost, "f"), default_portfolio_id, acc_id, leg_listing,
                ),
            )