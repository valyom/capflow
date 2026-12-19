import argparse
import sqlite3
from decimal import Decimal
from pathlib import Path

from importers import (
    IbkrFlexImporter,
    T212CsvImporter,
    persist_import_batch,
    record_fop_transfer,
)
from trade_store import DEFAULT_DATABASE_PATH


def main() -> None:
    parser = argparse.ArgumentParser(description="Import broker trades/cash or record FOP transfers.")
    parser.add_argument("files", nargs="*", help="CSV file(s) to import (for T212 or offline IBKR Flex CSV)")
    parser.add_argument("--broker", choices=("t212", "ibkr"), default="t212", help="Broker source (default: t212)")
    parser.add_argument("--account", default=None, help="Target account name in DB (e.g. T212, IBKR_JOINT)")
    parser.add_argument("--holders", nargs="+", default=["Default"], help="Account holder client names (e.g. Valyo Wife)")
    parser.add_argument("--flex-profile", default=None, help="Profile name in cfg/flex_query_cfg.json for IBKR")
    parser.add_argument(
        "--transfer",
        nargs=2,
        metavar=("ISIN_OR_TICKER", "SHARES"),
        help="Record FOP transfer (e.g. --transfer IE00BMC38736 118)",
    )
    parser.add_argument("--currency", default="EUR", help="Position currency for --transfer (default: EUR)")
    parser.add_argument("--to-ticker", default=None, help="Destination ticker if changed (e.g. VVSM)")
    parser.add_argument("--to-exchange", default=None, help="Destination exchange if changed (e.g. XETRA)")    
    parser.add_argument("--from-account", default="T212", help="Source account for --transfer (default: T212)")
    parser.add_argument("--to-account", default="IBKR_JOINT", help="Target account for --transfer (default: IBKR_JOINT)")
    parser.add_argument("--database", default=str(DEFAULT_DATABASE_PATH), help="SQLite database path")
    args = parser.parse_args()

    try:
        if args.transfer:
            ident, shares_str = args.transfer
            record_fop_transfer(
                identifier=ident,
                shares=Decimal(shares_str),
                from_account=args.from_account,
                to_account=args.to_account,
                currency=args.currency,
                to_ticker=args.to_ticker,
                to_exchange=args.to_exchange,
                database_path=args.database,
            )
            print(f"Recorded FOP transfer: {shares_str} {ident.upper()} ({args.from_account} -> {args.to_account}).")
            return

        account_name = args.account or ("T212" if args.broker == "t212" else "IBKR_JOINT")
        importer = T212CsvImporter() if args.broker == "t212" else IbkrFlexImporter(profile_name=args.flex_profile)

        sources = args.files if args.files else ([None] if args.broker == "ibkr" else [])
        if not sources:
            parser.error("Provide CSV file(s) for T212 import.")

        total_ins, total_dup = 0, 0
        for src in sources:
            batch = importer.parse(Path(src) if src else None)
            ins, dup = persist_import_batch(
                batch=batch,
                broker=args.broker.upper(),
                account_name=account_name,
                client_names=tuple(args.holders),
                database_path=args.database,
            )
            total_ins += ins
            total_dup += dup
        print(f"[{account_name}] Imported {total_ins} records; skipped {total_dup} duplicate(s).")
    except (OSError, ValueError, sqlite3.Error) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()