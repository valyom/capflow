
import os
import json
import argparse
import time
import sqlite3
import pandas as pd
import re
import sys 
from datetime import datetime
from i18n import configure_from_argv, set_language, tr
from ibkr_flex import fetch_flex_statement_csv, parse_flex_csv, FlexProfile
from prices import fetch_live_prices_with_bar_directions

# === КОНФИГУРАЦИЯ ===
# DEMO 1Year long : 216509060521778423042438
# REAL 1Year long : 722050685726041681228552
FLEX_TOKEN  = "FLEX_TOKEN" #= os.getenv("IBKR_FLEX_TOKEN", "216509060521778423042438")
QUERY_ID = "QUERY_ID"      #= os.getenv("IBKR_QUERY_ID", "1717880") #1727520(R) | 1717880(D) 

report_data:dict[str, str | None] = {FLEX_TOKEN: "", QUERY_ID: ""}

DB_PATH    = "swing_journal.db"
SAVE_FLEX_DUMP = os.getenv("IBKR_SAVE_FLEX_DUMP", "False").strip().lower() in {"1", "true", "yes", "on"}

GREEN  = "\033[92m"
YELLOW = "\033[93m"
RED    = "\033[91m"
CYAN   = "\033[96m"
BOLD   = "\033[1m"
RESET  = "\033[0m"

ANSI_RE = re.compile(r"\033\[[0-9;]*m")

def pad_ansi(text: str, width: int, align: str = "<") -> str:
    """Подравнява текст до точна видима ширина, игнорирайки ANSI цветовите кодове."""
    visible_len = len(ANSI_RE.sub("", text))
    pad = max(width - visible_len, 0)
    return f"{text}{' ' * pad}" if align == "<" else f"{' ' * pad}{text}"


def init_db():
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()

    cur.execute("""
        CREATE TABLE IF NOT EXISTS executions (
            exec_id TEXT PRIMARY KEY,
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
            account_id TEXT
        )
    """)
    # Таблица за заключване на първоначалния Stop Loss на всяка кампания (Campaign_ID)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS campaign_stops (
            campaign_id TEXT PRIMARY KEY,
            symbol TEXT,
            initial_sl REAL,
            current_sl REAL,
            initial_risk_amt REAL,
            updated_at TEXT,
            account_id TEXT
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS accounts (
            account_id TEXT PRIMARY KEY,
            account_alias TEXT NOT NULL DEFAULT 'Empty'
        )
    """)
    execution_columns = {row[1] for row in cur.execute("PRAGMA table_info(executions)")}
    if "close_price" not in execution_columns:
        cur.execute("ALTER TABLE executions ADD COLUMN close_price REAL")
    # Migrate databases created by earlier versions.
    for table in ("executions", "campaign_stops"):
        columns = {row[1] for row in cur.execute(f"PRAGMA table_info({table})")}
        if "account_id" not in columns:
            cur.execute(f"ALTER TABLE {table} ADD COLUMN account_id TEXT")
    cur.execute("UPDATE executions SET account_id = 'LEGACY' WHERE account_id IS NULL")
    cur.execute("UPDATE campaign_stops SET account_id = 'LEGACY' WHERE account_id IS NULL")
    if cur.execute("SELECT 1 FROM executions WHERE account_id = 'LEGACY' LIMIT 1").fetchone() or cur.execute("SELECT 1 FROM campaign_stops WHERE account_id = 'LEGACY' LIMIT 1").fetchone():
        cur.execute("INSERT OR IGNORE INTO accounts(account_id, account_alias) VALUES ('LEGACY', 'Legacy data')")
    else:
        cur.execute("DELETE FROM accounts WHERE account_id = 'LEGACY'")

    # Execution IDs are deduplicated within each account.
    pk_columns = [row[1] for row in sorted(
        (row for row in cur.execute("PRAGMA table_info(executions)") if row[5]),
        key=lambda row: row[5]
    )]
    if pk_columns != ["account_id", "exec_id"]:
        cur.execute("""
            CREATE TABLE executions_v2 (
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
            )
        """)
        cur.execute("""
            INSERT OR IGNORE INTO executions_v2
            (exec_id, trade_id, order_id, orig_order_id, symbol, side, qty, price, commission,
             realized_pnl, dt, currency, account_id, close_price)
            SELECT exec_id, trade_id, order_id, orig_order_id, symbol, side, qty, price, commission,
                   realized_pnl, dt, currency, COALESCE(NULLIF(account_id, ''), 'LEGACY'), close_price
            FROM executions
        """)
        cur.execute("DROP TABLE executions")
        cur.execute("ALTER TABLE executions_v2 RENAME TO executions")

    cur.execute("CREATE INDEX IF NOT EXISTS idx_executions_account_symbol_dt ON executions(account_id, symbol, dt)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_campaign_stops_account ON campaign_stops(account_id, campaign_id)")
    cur.execute("""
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
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS position_snapshot_meta (
            account_id TEXT PRIMARY KEY,
            snapshot_at TEXT NOT NULL
        )
    """)

    # Migrate campaign_stops to include sl_legs column if it doesn't exist
    # This column will store the legs of the stop loss for each campaign, 
    # allowing for more complex stop loss strategies in the future.
    stop_columns = {row[1] for row in cur.execute("PRAGMA table_info(campaign_stops)")}
    if "sl_legs" not in stop_columns:
        cur.execute("ALTER TABLE campaign_stops ADD COLUMN sl_legs TEXT")


    if "tp_legs" not in stop_columns:
        cur.execute("ALTER TABLE campaign_stops ADD COLUMN tp_legs TEXT")

    conn.commit()
    return conn

def auto_sync_sl_quantities(conn: sqlite3.Connection, open_positions: list[dict]) -> None:
    """Автоматично коригира количествата в sl_legs при частично затваряне на позиция."""
    cur = conn.cursor()
    updated = False
    for p in open_positions:
        st = p.get("stop_info")
        if st is None or (hasattr(st, "empty") and st.empty):
            continue
        actual_qty = abs(float(p["net_qty"]))
        raw_legs = st.get("sl_legs")
        if isinstance(raw_legs, str) and raw_legs.strip():
            legs = json.loads(raw_legs)
        else:
            legs = [{"qty": actual_qty, "price": float(st["current_sl"])}]

        sl_total_qty = sum(float(l["qty"]) for l in legs)
        if abs(sl_total_qty - actual_qty) > 1e-4 and actual_qty > 0:
            # Намаляваме пропорционално или от първите сегменти, докато съвпадне с actual_qty
            remaining = actual_qty
            new_legs = []
            for leg in legs:
                if remaining <= 0:
                    break
                take = min(float(leg["qty"]), remaining)
                new_legs.append({"qty": round(take, 4), "price": float(leg["price"])})
                remaining -= take
            new_weighted_sl = sum(l["qty"] * l["price"] for l in new_legs) / actual_qty
            cur.execute(
                "UPDATE campaign_stops SET current_sl = ?, sl_legs = ? WHERE campaign_id = ?",
                (round(new_weighted_sl, 4), json.dumps(new_legs), p["campaign_id"]),
            )
            st["current_sl"] = round(new_weighted_sl, 4)
            st["sl_legs"] = json.dumps(new_legs)
            updated = True
            print(f"{CYAN}[AUTO-SYNC SL] {p['symbol']} ({p['campaign_id']}): {tr('количеството на стопа е синхронизирано с позицията', 'stop quantity synced to open position')} ({actual_qty:g} @ {new_weighted_sl:.2f}){RESET}")
    if updated:
        conn.commit()

 

def save_flex_report(report_text: str, account_id: str) -> str:
    reports_dir = os.path.join("data", "flex_reports")
    os.makedirs(reports_dir, exist_ok=True)

    safe_account_id = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in account_id)
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    base_name = f"{safe_account_id}_{timestamp}_FlexReport"
    suffix = 0
    while True:
        suffix_text = f"_{suffix:02d}" if suffix else ""
        report_path = os.path.join(reports_dir, f"{base_name}{suffix_text}.csv")
        try:
            with open(report_path, "x", encoding="utf-8", newline="") as report_file:
                report_file.write(report_text)
            return report_path
        except FileExistsError:
            suffix += 1
 
def upsert_accounts(conn: sqlite3.Connection, *dataframes: pd.DataFrame) -> None:
    account_frames = [df for df in dataframes if "ClientAccountID" in df.columns]
    if not account_frames:
        raise ValueError(tr("Flex Query не съдържа ClientAccountID; не мога да разделя данните по акаунт.", "Flex Query has no ClientAccountID; cannot separate data by account."))
    cur = conn.cursor()
    for df in account_frames:
        account_cols = [c for c in ("ClientAccountID", "AccountAlias") if c in df.columns]
        for _, row in df[account_cols].drop_duplicates().iterrows():
            account_id = str(row.get("ClientAccountID", "")).strip()
            if not account_id or account_id.lower() == "nan":
                continue
            alias = str(row.get("AccountAlias", "")).strip()
            if not alias or alias.lower() == "nan":
                alias = "Empty"
            cur.execute("""
                INSERT INTO accounts(account_id, account_alias) VALUES (?, ?)
                ON CONFLICT(account_id) DO UPDATE SET account_alias = excluded.account_alias
            """, (account_id, alias))
    conn.commit()


def select_account(conn: sqlite3.Connection, account_ids: list[str] | None = None) -> str:
    if account_ids is None:
        rows = conn.execute("""
        SELECT a.account_id, a.account_alias, COUNT(e.exec_id) AS executions
        FROM accounts a LEFT JOIN executions e ON e.account_id = a.account_id
        GROUP BY a.account_id, a.account_alias
        ORDER BY a.account_id
        """).fetchall()
    else:
        ids = sorted(set(account_ids))
        if not ids:
            raise RuntimeError(tr("Flex CSV не съдържа ClientAccountID.", "Flex CSV contains no ClientAccountID."))
        placeholders = ",".join("?" for _ in ids)
        aliases = dict(conn.execute(
            f"SELECT account_id, account_alias FROM accounts WHERE account_id IN ({placeholders})", ids
        ).fetchall())
        rows = [(account_id, aliases.get(account_id, "Empty"), 0) for account_id in ids]
        if len(rows) == 1:
            return rows[0][0]
    if not rows:
        raise RuntimeError(tr("В базата няма акаунти.", "No accounts in the database."))
    print(f"\n{BOLD}{tr('Избери акаунт: (q за изход)', 'Select account: (q to quit)')}{RESET}")
    for i, (account_id, alias, count) in enumerate(rows, 1):
        shown_alias = alias or "Empty"
        print(f"  {i}. {account_id} | {shown_alias} ({count} {tr('изпълнения', 'executions')})")
    while True:
        choice = input(tr("Номер на акаунт: ", "Account number: ")).strip()
        if choice.lower() in ["q", "я"]:
            raise SystemExit(0)
        if choice.isdigit() and 1 <= int(choice) <= len(rows):
            return rows[int(choice) - 1][0]
        print(tr("Невалиден избор. Въведи номер от списъка.", "Invalid choice. Enter a number from the list."))


def save_executions(conn: sqlite3.Connection, df: pd.DataFrame) -> int:
    if df.empty:
        return 0

    df.columns = [c.replace(" ", "").strip() for c in df.columns]

    exec_col  = "IBExecID" if "IBExecID" in df.columns else ("IBExecutionID" if "IBExecutionID" in df.columns else "ExecID")
    order_col = "IBOrderID" if "IBOrderID" in df.columns else "OrderID"
    price_col = "TradePrice" if "TradePrice" in df.columns else "Price"
    comm_col  = "IBCommission" if "IBCommission" in df.columns else "Commission"
    dt_col    = next((c for c in ("DateTime", "Date/Time", "TradeDate", "Date") if c in df.columns), None)
    pnl_col   = "FifoPnlRealized" if "FifoPnlRealized" in df.columns else "RealizedP/L"
    currency_col = "CurrencyPrimary" if "CurrencyPrimary" in df.columns else "Currency"

    inserted = 0
    cur = conn.cursor()

    for _, row in df.iterrows():
        lod = str(row.get("LevelOfDetail", "EXECUTION")).strip().upper()
        if lod not in ("EXECUTION", "NAN", ""):
            continue

        symbol = str(row.get("Symbol", "")).strip()
        if not symbol or symbol == "nan" or "." in symbol:
            continue

        exec_id = str(row.get(exec_col, "")).strip()
        if not exec_id or exec_id == "nan":
            continue

        side = str(row.get("Buy/Sell", "")).strip().upper()
        qty = abs(float(row.get("Quantity", 0)))
        if qty == 0:
            continue
        signed_qty = qty if side == "BUY" else -qty

        dt_raw = str(row.get(dt_col, "")).strip() if dt_col else ""
        dt_clean = dt_raw.replace(";", " ")
        try:
            dt_iso = datetime.strptime(dt_clean, "%Y%m%d %H%M%S").strftime("%Y-%m-%d %H:%M:%S")
        except ValueError:
            try:
                dt_iso = datetime.strptime(dt_clean, "%Y%m%d").strftime("%Y-%m-%d 00:00:00")
            except ValueError:
                dt_iso = dt_clean

        realized_val = pd.to_numeric(row.get(pnl_col, 0), errors="coerce")
        if pd.isna(realized_val):
            realized_val = 0.0
        currency = str(row.get(currency_col, "N/A")).strip()
        if not currency or currency.lower() == "nan":
            currency = "N/A"

        cur.execute("""
            INSERT OR IGNORE INTO executions
            (exec_id, trade_id, order_id, orig_order_id, symbol, side, qty, price, commission, realized_pnl, dt, currency, account_id, close_price)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            exec_id,
            str(row.get("TradeID", "")),
            str(row.get(order_col, "")),
            str(row.get("OrigOrderID", "")),
            symbol,
            side,
            signed_qty,
            float(row.get(price_col, 0)),
            abs(float(row.get(comm_col, 0))),
            float(realized_val),
            dt_iso,
            currency,
            str(row.get("ClientAccountID", "")).strip(),
            pd.to_numeric(row.get("ClosePrice"), errors="coerce")
        ))
        if cur.rowcount > 0:
            inserted += 1
        close_price = pd.to_numeric(row.get("ClosePrice"), errors="coerce")
        cur.execute("""
            UPDATE executions
            SET currency = ?, close_price = COALESCE(?, close_price)
            WHERE exec_id = ? AND account_id = ?
        """, (
            currency,
            None if pd.isna(close_price) else float(close_price),
            exec_id,
            str(row.get("ClientAccountID", "")).strip()
        ))

    conn.commit()
    return inserted


def save_positions_snapshot(conn: sqlite3.Connection, df: pd.DataFrame, account_id: str) -> int:
    if "ClientAccountID" not in df.columns:
        raise ValueError("Open Positions секцията няма ClientAccountID.")
    df = df.copy()
    df.columns = [c.replace(" ", "").strip() for c in df.columns]
    currency_col = "CurrencyPrimary" if "CurrencyPrimary" in df.columns else "Currency"
    if not {"Symbol", "Quantity"}.issubset(df.columns):
        raise ValueError("Open Positions секцията трябва да съдържа Symbol и Quantity.")

    account_rows = df[df["ClientAccountID"].astype(str).str.strip() == account_id]
    snapshot_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    cur = conn.cursor()
    cur.execute("DELETE FROM positions_current WHERE account_id = ?", (account_id,))

    saved = 0
    for _, row in account_rows.iterrows():
        symbol = str(row.get("Symbol", "")).strip()
        if not symbol or symbol.lower() == "nan":
            continue
        currency = str(row.get(currency_col, "N/A")).strip()
        if not currency or currency.lower() == "nan":
            currency = "N/A"
        conid_value = str(row.get("Conid", "")).strip()
        conid = conid_value if conid_value and conid_value.lower() != "nan" else None
        position_key = conid or f"{currency}:{symbol}"
        quantity = pd.to_numeric(row.get("Quantity"), errors="coerce")
        if pd.isna(quantity) or float(quantity) == 0:
            continue
        mark_price = pd.to_numeric(row.get("MarkPrice"), errors="coerce")
        open_price = pd.to_numeric(row.get("OpenPrice"), errors="coerce")
        unrealized = pd.to_numeric(row.get("FifoPnlUnrealized"), errors="coerce")
        open_datetime = str(row.get("OrderTime", "")).strip() #OpenDateTime -> OrderTime
        if open_datetime.lower() == "nan":
            open_datetime = ""
        cur.execute("""
            INSERT OR REPLACE INTO positions_current
            (account_id, position_key, conid, currency, symbol, quantity, mark_price,
             open_price, unrealized_pnl, open_datetime, snapshot_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            account_id, position_key, conid, currency, symbol, float(quantity),
            None if pd.isna(mark_price) else float(mark_price),
            None if pd.isna(open_price) else float(open_price),
            None if pd.isna(unrealized) else float(unrealized),
            open_datetime, snapshot_at
        ))
        saved += 1

    cur.execute("""
        INSERT OR REPLACE INTO position_snapshot_meta(account_id, snapshot_at)
        VALUES (?, ?)
    """, (account_id, snapshot_at))
    conn.commit()
    return saved

def parse_campaigns_data(conn: sqlite3.Connection, account_id: str):
    df = pd.read_sql_query("SELECT * FROM executions WHERE account_id = ? ORDER BY symbol, dt, exec_id", conn, params=(account_id,))
    stops_df = pd.read_sql_query("SELECT * FROM campaign_stops WHERE account_id = ?", conn, params=(account_id,))
    stops_map = {r["campaign_id"]: r for _, r in stops_df.iterrows()}
  
    def stop_for_campaign(campaign_id: str, symbol: str, start_date: str):
        exact = stops_map.get(campaign_id)
        if exact is not None:
            return exact
        # Резервно търсене по дата само за стари записи без _01/_02 индекс
        if not re.search(r"_\d{2}$", campaign_id):
            date_marker = f"_{start_date}_"
            matches = stops_df[
                (stops_df["symbol"] == symbol)
                & stops_df["campaign_id"].astype(str).str.contains(date_marker, regex=False)
            ]
            return matches.iloc[0] if not matches.empty else None
        return None

    campaigns = []
    open_positions = []

    if df.empty:
        return campaigns, open_positions

    for symbol, group in df.groupby("symbol"):
        net_qty = 0.0
        camp_idx = 0
        legs = []

        for _, row in group.iterrows():
            if abs(net_qty) < 1e-6:
                camp_idx += 1
                legs = []

            legs.append(row)
            net_qty = round(net_qty + row["qty"], 6)

            if abs(net_qty) < 1e-6 and legs:
                direction = 1 if legs[0]["qty"] > 0 else -1
                opening_legs = [x for x in legs if x["qty"] * direction > 0]
                closing_legs = [x for x in legs if x["qty"] * direction < 0]
                opening_value = sum(abs(x["qty"]) * x["price"] for x in opening_legs)
                opening_qty = sum(abs(x["qty"]) for x in opening_legs)
                closing_value = sum(abs(x["qty"]) * x["price"] for x in closing_legs)
                avg_entry = opening_value / opening_qty if opening_qty > 0 else 0.0
                total_comm     = sum(x["commission"] for x in legs)
                net_pnl        = direction * (closing_value - opening_value) - total_comm
                ret_pct        = (net_pnl / opening_value) * 100 if opening_value > 0 else 0.0

                first_open = opening_legs[0]
                last_close = closing_legs[-1]
                start_dt = datetime.strptime(first_open["dt"], "%Y-%m-%d %H:%M:%S")
                end_dt   = datetime.strptime(last_close["dt"], "%Y-%m-%d %H:%M:%S")
                hold_days = max((end_dt - start_dt).total_seconds() / 86400.0, 0.01)

                camp_id = f"{account_id}_{symbol}_{start_dt.strftime('%Y%m%d')}_{camp_idx:02d}"
                stop_info = stop_for_campaign(camp_id, symbol, start_dt.strftime("%Y%m%d"))
                if stop_info is not None:
                    camp_id = stop_info["campaign_id"]
                init_risk = stop_info["initial_risk_amt"] if stop_info is not None else None
                r_mult = (net_pnl / init_risk) if (init_risk and init_risk > 0) else None

                campaigns.append({
                    "campaign_id": camp_id,
                    "symbol": symbol,
                    "legs_count": len(legs),
                    "entry_dt": first_open["dt"],
                    "exit_dt": last_close["dt"],
                    "hold_days": hold_days,
                    "avg_entry": avg_entry,
                    "invested": opening_value,
                    "net_pnl": net_pnl,
                    "ret_pct": ret_pct,
                    "r_mult": r_mult,
                    "comm": total_comm,
                    "currency": first_open["currency"]
                })
                legs = []

        if abs(net_qty) >= 1e-6 and legs:
            direction = 1 if net_qty > 0 else -1
            opening_legs = [x for x in legs if x["qty"] * direction > 0]
            if not opening_legs:
                continue
            first_open = opening_legs[0]
            start_dt = datetime.strptime(first_open["dt"], "%Y-%m-%d %H:%M:%S")
            camp_id = f"{account_id}_{symbol}_{start_dt.strftime('%Y%m%d')}_{camp_idx:02d}"
            stop_info = stop_for_campaign(camp_id, symbol, start_dt.strftime("%Y%m%d"))
            if stop_info is not None:
                camp_id = stop_info["campaign_id"]

            opening_value = sum(abs(x["qty"]) * x["price"] for x in opening_legs)
            opening_qty = sum(abs(x["qty"]) for x in opening_legs)
            avg_entry = opening_value / opening_qty if opening_qty > 0 else 0.0

            valid_close_prices = pd.to_numeric(group["close_price"], errors="coerce").dropna()
            close_price = float(valid_close_prices.iloc[-1]) if not valid_close_prices.empty else None
            open_positions.append({
                "campaign_id": camp_id,
                "symbol": symbol,
                "net_qty": net_qty,
                "avg_entry": avg_entry,
                "legs_count": len(legs),
                "commission": sum(x["commission"] for x in legs),
                "close_price": close_price,
                "currency": first_open["currency"],
                "stop_info": stop_info,
                "entry_dt": start_dt
            })

    return campaigns, open_positions


def current_positions(conn: sqlite3.Connection, account_id: str, execution_positions: list[dict]) -> list[dict]:
    snapshot = pd.read_sql_query(
        "SELECT * FROM positions_current WHERE account_id = ? ORDER BY currency, symbol",
        conn, params=(account_id,)
    )
    if snapshot.empty:
        has_snapshot = conn.execute(
            "SELECT 1 FROM position_snapshot_meta WHERE account_id = ?", (account_id,)
        ).fetchone()
        return [] if has_snapshot else execution_positions

    derived_by_symbol = {(p["symbol"], p["currency"]): p for p in execution_positions}
    stops_df = pd.read_sql_query(
        "SELECT * FROM campaign_stops WHERE account_id = ?", conn, params=(account_id,)
    )
    stops_by_id = {row["campaign_id"]: row for _, row in stops_df.iterrows()}

    positions = []
    for _, row in snapshot.iterrows():
        symbol = row["symbol"]
        currency = row["currency"] or "N/A"
        derived = derived_by_symbol.get((symbol, currency))
        campaign_id = derived["campaign_id"] if derived else f"{account_id}_{currency}_{symbol}_POSITION"
        positions.append({
            "campaign_id": campaign_id,
            "symbol": symbol,
            "net_qty": row["quantity"],
            "avg_entry": row["open_price"] if pd.notna(row["open_price"]) else (derived["avg_entry"] if derived else 0.0),
            "legs_count": derived["legs_count"] if derived else 0,
            "commission": derived["commission"] if derived else 0.0,
            "close_price": row["mark_price"] if pd.notna(row["mark_price"]) else None,
            "unrealized_pnl": row["unrealized_pnl"] if pd.notna(row["unrealized_pnl"]) else None,
            "currency": currency,
            "stop_info": derived["stop_info"] if derived else stops_by_id.get(campaign_id),
            "entry_dt": derived["entry_dt"] if derived   else None
        })
    return positions

def parse_sl_specs(specs: list[str], total_qty: float) -> tuple[float, list[dict]]:
    """
    Приема ['124.29'] или ['5@124.29', '5@125.78'].
    Връща (среднопретеглена_цена, списък_от_части).
    """
    abs_total = abs(total_qty)
    if len(specs) == 1 and "@" not in specs[0]:
        price = float(specs[0])
        return price, [{"qty": abs_total, "price": price}]

    legs = []
    specified_qty = 0.0
    weighted_sum = 0.0
    for item in specs:
        if "@" not in item:
            raise ValueError(
                tr(
                    f"Невалиден формат '{item}'. Използвай КОЛИЧЕСТВО@ЦЕНА, напр. 5@124.29",
                    f"Invalid format '{item}'. Use QTY@PRICE, e.g. 5@124.29",
                )
            )
        q_str, p_str = item.split("@", 1)
        q = abs(float(q_str))
        p = float(p_str)
        if q <= 0 or p <= 0:
            raise ValueError(tr("Количеството и цената трябва да са положителни.", "Quantity and price must be positive."))
        legs.append({"qty": q, "price": p})
        specified_qty += q
        weighted_sum += q * p

    if abs(specified_qty - abs_total) > 1e-4:
        raise ValueError(
            tr(
                f"Сборът на акциите ({specified_qty:g}) не съвпада с отворената позиция ({abs_total:g})!",
                f"Specified quantity ({specified_qty:g}) does not match open position ({abs_total:g})!",
            )
        )

    weighted_avg = weighted_sum / specified_qty
    return weighted_avg, legs

def _find_open_position(conn: sqlite3.Connection, target_ref: str, account_id: str) -> dict | None:
    ref = target_ref.upper().strip()
    _, execution_positions = parse_campaigns_data(conn, account_id)
    open_positions = current_positions(conn, account_id, execution_positions)
    return next(
        (p for p in open_positions if p["symbol"].upper() == ref or p["campaign_id"].upper() == ref),
        None,
    )

def set_stop_loss(conn: sqlite3.Connection, symbol: str, sl_specs: list[str], account_id: str):
    symbol = symbol.upper().strip()

    target = _find_open_position(conn, symbol, account_id)
    if not target:
        print(f"{RED}{tr('Не е намерена отворена позиция за', 'No open position found for')} {symbol}.{RESET}")
        return

    sl_price, legs = parse_sl_specs(sl_specs, target["net_qty"])
    legs_json = json.dumps(legs)

    camp_id = target["campaign_id"]
    avg_entry = target["avg_entry"]
    qty = abs(target["net_qty"])
    risk_per_share = max(avg_entry - sl_price, 0.0) if target["net_qty"] > 0 else max(sl_price - avg_entry, 0.0)
    total_risk_amt = round(risk_per_share * qty, 2)
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    cur = conn.cursor()
    cur.execute("SELECT initial_sl, initial_risk_amt FROM campaign_stops WHERE campaign_id = ?", (camp_id,))
    existing = cur.fetchone()

    legs_text = ", ".join(f"{l['qty']:g}@{l['price']:.2f}" for l in legs)

    if existing:
        is_resetting_initial = (
            existing[1] is None
            or existing[1] <= 0
            or abs(float(existing[0]) - sl_price) < 1e-4
        )
        new_init_risk = total_risk_amt if is_resetting_initial else existing[1]
        new_init_sl = sl_price if is_resetting_initial else existing[0]
        cur.execute("""
            UPDATE campaign_stops
            SET initial_sl = ?, current_sl = ?, initial_risk_amt = ?, sl_legs = ?, updated_at = ?
            WHERE campaign_id = ?
        """, (new_init_sl, sl_price, new_init_risk, legs_json, now_str, camp_id))
        init_r_locked = new_init_risk
        print(f"{GREEN}{tr('Обновен SL за', 'Updated SL for')} {camp_id}: [{legs_text}] ({tr('Среден', 'Avg')}: {sl_price:.2f} | {tr('Първоначален 1R заключен', 'Initial 1R locked')}: {init_r_locked:.2f} {target['currency']}){RESET}")
    else:
        cur.execute("""
            INSERT INTO campaign_stops (campaign_id, symbol, initial_sl, current_sl, initial_risk_amt, updated_at, account_id, sl_legs)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """, (camp_id, symbol, sl_price, sl_price, total_risk_amt, now_str, account_id, legs_json))
        print(f"{GREEN}{tr('Записан начален SL за', 'Saved initial SL for')} {camp_id}: [{legs_text}] ({tr('Среден', 'Avg')}: {sl_price:.2f}) | {tr('Заключен 1R риск', 'Locked 1R risk')}: {BOLD}{total_risk_amt:.2f} {target['currency']}{RESET}")

    conn.commit()

def set_breakeven_stop(conn: sqlite3.Connection, symbol: str, account_id: str) -> None:
    """Мести текущия SL на нетния вход (avg_entry + комисиони от IBKR), запазвайки initial_risk_amt."""
    symbol = symbol.upper().strip()

    target = _find_open_position(conn, symbol, account_id)
    if not target:
        print(f"{RED}{tr('Не е намерена отворена позиция за', 'No open position found for')} {symbol}.{RESET}")
        return

    qty = abs(float(target["net_qty"]))
    if qty <= 0:
        return
    is_long = float(target["net_qty"]) > 0
    avg_entry = float(target["avg_entry"])
    comm_per_share = float(target.get("commission") or 0.0) / qty
    be_price = round(avg_entry + comm_per_share if is_long else avg_entry - comm_per_share, 2)

    set_stop_loss(conn, symbol, [f"{be_price:.2f}"], account_id)

def set_take_profit(conn: sqlite3.Connection, symbol: str, tp_specs: list[str], account_id: str) -> None:
    symbol = symbol.upper().strip()

    target = _find_open_position(conn, symbol, account_id)
    if not target:
        print(f"{RED}{tr('Не е намерена отворена позиция за', 'No open position found for')} {symbol}.{RESET}")
        return

    _, legs = parse_sl_specs(tp_specs, target["net_qty"])
    is_long = float(target["net_qty"]) > 0
    legs = sorted(legs, key=lambda x: float(x["price"]), reverse=not is_long)
    legs_json = json.dumps(legs)
    camp_id = target["campaign_id"]
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    cur = conn.cursor()
    cur.execute("SELECT 1 FROM campaign_stops WHERE campaign_id = ?", (camp_id,))
    if cur.fetchone():
        cur.execute("UPDATE campaign_stops SET tp_legs = ?, updated_at = ? WHERE campaign_id = ?", (legs_json, now_str, camp_id))
    else:
        cur.execute(
            "INSERT INTO campaign_stops (campaign_id, symbol, initial_sl, current_sl, initial_risk_amt, updated_at, account_id, tp_legs) VALUES (?, ?, 0, 0, 0, ?, ?, ?)",
            (camp_id, symbol, now_str, account_id, legs_json),
        )
    conn.commit()
    legs_text = ", ".join(f"{l['qty']:g}@{l['price']:.2f}" for l in legs)
    print(f"{GREEN}{tr('Записани целеви нива за', 'Saved target levels for')} {camp_id}: [{legs_text}]{RESET}")


def auto_sync_tp_quantities(conn: sqlite3.Connection, open_positions: list[dict]) -> None:
    """Премахва изпълнените най-ниски TP стъпала при частично прибиране на печалба."""
    cur = conn.cursor()
    updated = False
    for p in open_positions:
        st = p.get("stop_info")
        if st is None or (hasattr(st, "empty") and st.empty):
            continue
        raw_tp = st.get("tp_legs")
        if not (isinstance(raw_tp, str) and raw_tp.strip()):
            continue

        actual_qty = abs(float(p["net_qty"]))
        is_long = float(p["net_qty"]) > 0
        legs = sorted(json.loads(raw_tp), key=lambda x: float(x["price"]), reverse=not is_long)
        tp_total_qty = sum(float(l["qty"]) for l in legs)

        if tp_total_qty - actual_qty > 1e-4 and actual_qty > 0:
            remaining = actual_qty
            kept_legs = []
            for leg in reversed(legs):
                if remaining <= 0:
                    break
                take = min(float(leg["qty"]), remaining)
                kept_legs.append({"qty": round(take, 4), "price": float(leg["price"])})
                remaining -= take
            kept_legs.sort(key=lambda x: float(x["price"]), reverse=not is_long)
            new_json = json.dumps(kept_legs)
            cur.execute("UPDATE campaign_stops SET tp_legs = ? WHERE campaign_id = ?", (new_json, p["campaign_id"]))
            st["tp_legs"] = new_json
            updated = True
            print(f"{CYAN}[AUTO-SYNC TP] {p['symbol']} ({p['campaign_id']}): {tr('TP стъпалата са обновени за оставащите', 'TP legs synced to remaining')} {actual_qty:g}{RESET}")
    if updated:
        conn.commit()



def print_header(
    cdf: pd.DataFrame | None,
    date_from: str | None = None,
    date_to: str | None = None,
):
    if date_from and date_to:
        period_lbl = f"{date_from} → {date_to}"
    elif date_from:
        period_lbl = f"{tr('от', 'from')} {date_from}"
    else:
        period_lbl = tr("цялата история", "all time")

    print(f"\n{BOLD}=== {tr('СУИНГ СТАТИСТИКА ПО КАМПАНИИ', 'SWING PERFORMANCE BY CAMPAIGN')} ({period_lbl}) ==={RESET}")
    if cdf is not None and not cdf.empty:
        # Разделяме сделките на Печеливши, Break-Even (в зоната +/- 0.10R или +/- 1.50$) и Губещи
        def _is_be(row) -> bool:
            if pd.notna(row["r_mult"]):
                return abs(float(row["r_mult"])) <= 0.10
            return abs(float(row["net_pnl"])) <= 1.50

        be_mask = cdf.apply(_is_be, axis=1)
        be_trades = cdf[be_mask]
        winners   = cdf[(~be_mask) & (cdf["net_pnl"] > 0)]
        losers    = cdf[(~be_mask) & (cdf["net_pnl"] <= 0)]

        decisive_cnt = len(winners) + len(losers)
        batting_avg  = (len(winners) / decisive_cnt * 100.0) if decisive_cnt > 0 else 0.0
        avg_win      = winners["net_pnl"].mean() if not winners.empty else 0.0
        avg_loss     = losers["net_pnl"].mean() if not losers.empty else 0.0
        wl_ratio     = abs(avg_win / avg_loss) if avg_loss != 0 else float("inf")
        expectancy   = cdf["net_pnl"].mean()

        hold_win  = winners["hold_days"].mean() if not winners.empty else 0.0
        hold_loss = losers["hold_days"].mean() if not losers.empty else 0.0

        valid_r   = cdf["r_mult"].dropna()
        avg_r_str = f"{valid_r.mean():+.2f} R" if not valid_r.empty else tr("N/A (няма записан SL)", "N/A (no SL recorded)")

        total_comm  = float(cdf["comm"].sum())
        net_total   = float(cdf["net_pnl"].sum())
        gross_total = net_total + total_comm
        avg_comm    = total_comm / len(cdf)
        comm_drag   = (total_comm / gross_total * 100.0) if gross_total > 0 else 0.0

        print(
            f"{tr('Затворени кампании', 'Closed campaigns'):<26}: {BOLD}{len(cdf)}{RESET} "
            f"({tr('Печеливши', 'Winners')}: {GREEN}{len(winners)}{RESET} | "
            f"BE: {YELLOW}{len(be_trades)}{RESET} | "
            f"{tr('Губещи', 'Losers')}: {RED}{len(losers)}{RESET})"
        )
        print(f"{tr('Успеваемост (без BE)', 'Win Rate (excl. BE)'):<26}: {BOLD}{batting_avg:.1f}%{RESET}")
        print(f"{tr('Средна печалба', 'Average Winner'):<26}: {GREEN}+{avg_win:.2f}${RESET} ({winners['ret_pct'].mean() if not winners.empty else 0:.2f}%)")
        print(f"{tr('Средна загуба', 'Average Loser'):<26}: {RED}{avg_loss:.2f}${RESET} ({losers['ret_pct'].mean() if not losers.empty else 0:.2f}%)")
        print(f"{'Win/Loss Ratio':<26}: {BOLD}{wl_ratio:.2f} : 1{RESET}")
        print(f"{tr('Очаквана стойност / сделка', 'Expectancy / trade'):<26}: {BOLD}{expectancy:+.2f}${RESET} | {tr('Средно R-Multiple', 'Average R-multiple')}: {BOLD}{avg_r_str}{RESET}")
        print(f"{tr('Средно задържане (W / L)', 'Average hold (W / L)'):<26}: {CYAN}{hold_win:.1f} {tr('д.', 'd')}{RESET} / {CYAN}{hold_loss:.1f} {tr('д.', 'd')}{RESET}")
        drag_txt = f" ({comm_drag:.1f}% {tr('от брутната печалба', 'of gross profit')})" if gross_total > 0 else ""
        print(
            f"{tr('Платени комисиони (затв.)', 'Commissions paid (closed)'):<26}: "
            f"{YELLOW}{total_comm:.2f}${RESET} ({tr('средно', 'avg')} {avg_comm:.2f}$/{tr('камп.', 'camp.')}){drag_txt}"
        )
        print(
            f"{tr('Брутен -> Чист P&L', 'Gross -> Net P&L'):<26}: "
            f"{gross_total:+.2f}$ -> {BOLD}{GREEN if net_total >= 0 else RED}{net_total:+.2f}${RESET}"
        )
    else:
        print(f"{YELLOW}{tr('Няма напълно затворени кампании за избрания период.', 'No fully closed campaigns for the selected period.')}{RESET}")

def unrealized_pnl_text(open_positions, live_prices):
    unrealized_by_currency = {}
    missing_price_currencies = set()
    for position in open_positions:
        currency = position["currency"] or "N/A"
        live_p = live_prices.get(position["symbol"])
        if live_p is not None:
            pnl = (live_p - position["avg_entry"]) * position["net_qty"] - position["commission"]
        elif position.get("unrealized_pnl") is not None:
            pnl = position["unrealized_pnl"]
        elif position["close_price"] is not None:
            pnl = (position["close_price"] - position["avg_entry"]) * position["net_qty"] - position["commission"]
        else:
            missing_price_currencies.add(currency)
            continue
        unrealized_by_currency[currency] = unrealized_by_currency.get(currency, 0.0) + pnl

    if open_positions:
        unrealized_parts = []
        for currency in sorted(set(unrealized_by_currency) | missing_price_currencies):
            if currency in missing_price_currencies:
                unrealized_parts.append(f"N/A {currency} ({tr('липсва цена', 'missing price')})")
            else:
                unrealized_parts.append(f"{unrealized_by_currency[currency]:+.2f} {currency}")
        return " | ".join(unrealized_parts) or "N/A"

    return tr("0.00 (няма отворени позиции)", "0.00 (no open positions)")


def realized_pnl_by_currency(campaigns):
    realized_by_currency = {}
    for campaign in campaigns:
        currency = campaign["currency"] or "N/A"
        realized_by_currency[currency] = realized_by_currency.get(currency, 0.0) + campaign["net_pnl"]
    return realized_by_currency


def _format_current_price(price: float | None, is_green_bar: bool | None) -> str:
    if price is None:
        return f"{'N/A':>7}"
    if is_green_bar is None:
        return f"{BOLD}{price:>7.2f}{RESET}"
    color = GREEN if is_green_bar else RED
    return f"{color}{BOLD}{price:>7.2f}{RESET}"


def print_report(
    conn: sqlite3.Connection,
    account_id: str,
    closed_limit: int | None = 5,
    date_from: str | None = None,
    date_to: str | None = None,
):
    campaigns, execution_positions = parse_campaigns_data(conn, account_id)
    open_positions = current_positions(conn, account_id, execution_positions)

    auto_sync_sl_quantities(conn, open_positions)
    auto_sync_tp_quantities(conn, open_positions)

    live_quotes = (
        fetch_live_prices_with_bar_directions([p["symbol"] for p in open_positions])
        if open_positions
        else {}
    )
    live_prices = {symbol: quote[0] for symbol, quote in live_quotes.items()}
    daily_bar_directions = {symbol: quote[1] for symbol, quote in live_quotes.items()}

    all_cdf = pd.DataFrame(campaigns) if campaigns else None
    header_cdf = all_cdf
    if all_cdf is not None and not all_cdf.empty:
        exit_dates = all_cdf["exit_dt"].str.slice(0, 10)
        if date_from:
            header_cdf = header_cdf[exit_dates >= date_from]
            exit_dates = header_cdf["exit_dt"].str.slice(0, 10)
        if date_to:
            header_cdf = header_cdf[exit_dates <= date_to]

    filtered_campaigns = header_cdf.to_dict("records") if (header_cdf is not None and not header_cdf.empty) else []
    realized_by_currency = realized_pnl_by_currency(filtered_campaigns)

    print_header(header_cdf, date_from=date_from, date_to=date_to)

    # Обобщен P&L
    realized_text = (
        " | ".join(f"{amount:+.2f} {currency}" for currency, amount in sorted(realized_by_currency.items()))
        or tr("0.00 (няма затворени кампании)", "0.00 (no closed campaigns)")
    )
    unrealized_text = unrealized_pnl_text(open_positions, live_prices)
    print(f"{tr('P/L (затворени кампании)', 'P/L (closed campaigns)'):<26}: {BOLD}{realized_text}{RESET}")
    print(f"{tr('Unrealized / Open P/L', 'Unrealized / Open P/L'):<26}: {BOLD}{unrealized_text}{RESET}")

    # Таблица със затворени кампании (управлявана от --closed)
    if all_cdf  is not None and not all_cdf .empty and (closed_limit is None or closed_limit > 0):
        sorted_cdf = all_cdf .sort_values(by="exit_dt", ascending=False)
        shown_cdf = sorted_cdf if closed_limit is None else sorted_cdf.head(closed_limit)

        print(f"\n{BOLD}{'CAMPAIGN ID':<27} {tr('ЧАСТИ', 'LEGS'):>5} {tr('ВХОД', 'ENTRY'):<19} {tr('ИЗХОД', 'EXIT'):<19} {tr('ДНИ', 'DAYS'):>6} {tr('КОМИС.', 'COMM'):>7} {tr('ЧИСТ P&L', 'NET P&L'):>10} {'%':>7} {'R-MULT':>8}{RESET}")
        print("-" * 116)
        for _, r in shown_cdf.iterrows():
            c = GREEN if r["net_pnl"] > 0 else RED
            r_str = f"{r['r_mult']:>+7.2f}R" if pd.notna(r["r_mult"]) else "     N/A"
            print(f"{r['campaign_id']:<27} {r['legs_count']:>5} {r['entry_dt']:<19} {r['exit_dt']:<19} {r['hold_days']:>6.1f} {YELLOW}{r['comm']:>6.2f}${RESET} {c}{r['net_pnl']:>+9.2f}${RESET} {c}{r['ret_pct']:>+6.2f}%{RESET} {c}{r_str}{RESET}")
            
        if closed_limit is not None and len(all_cdf ) > closed_limit:
            print(f"{CYAN}{tr(f'Показани последните {closed_limit} от общо {len(cdf)} затворени кампании (--closed all за всички).', f'Showing last {closed_limit} of {len(cdf)} closed campaigns (--closed all for all).')}{RESET}")

    # Таблица с отворени кампании (симетрични ценови колони + ЦЕЛ (% / R) и РИСК %)
    if open_positions:
        print(f"\n{BOLD}=== {tr('ОТВОРЕНИ КАМПАНИИ И ПРОВЕРКА ЗА STOP LOSS', 'OPEN CAMPAIGNS AND STOP LOSS CHECK')} ==={RESET}")
        header = (
            f"{tr('ТИКЕР', 'TICKER'):<6} "
            f"{tr('ДАТА', 'DATE'):<10} "
            f"{tr('ПОЗИЦИЯ', 'POSITION'):>13} "
            f"{tr('КОМИС.', 'COMM'):>7} "
            f"{tr('СЕГА', 'NOW'):>7}   "
            f"{'SL':>13}   "
            f"{'TP':>13}   "
            f"{tr('ЦЕЛ (% / R)', 'TARGET (% / R)'):>15}  "
            f"{tr('РИСК %', 'RISK %'):>7}  "
            f"{tr('1R (РИСК)', '1R (RISK)'):>15}  "
            f"{'R-MULT':>7}"
        )
        print(BOLD + header + RESET)
        print("-" * 121)

        total_open_risk_by_curr: dict[str, float] = {}
        total_locked_by_curr: dict[str, float] = {}
        risky_cnt = 0
        riskfree_cnt = 0
        unprotected_cnt = 0

        for p in open_positions:
            st = p["stop_info"]
            open_date = p["entry_dt"].strftime("%Y-%m-%d") if p.get("entry_dt") else "N/A"
            ticker_col = f"{BOLD}{p['symbol']:<6}{RESET}"
            entry_p = float(p["avg_entry"])
            qty_entry = f"{p['net_qty']:>6.2f}@{CYAN}{entry_p:6.2f}{RESET}"

            live_p = live_prices.get(p["symbol"])
            now_col = _format_current_price(
                live_p, daily_bar_directions.get(p["symbol"])
            )

            if st is None:
                unprotected_cnt += 1
                alarm_txt = f"{RED}{BOLD}⚠️ [{tr('АЛАРМА: НЯМА ЗАПИСАН STOP LOSS!', 'ALERT: NO STOP LOSS RECORDED!')}]{RESET}"
                print(f"{pad_ansi(ticker_col, 6)} {open_date} {pad_ansi(qty_entry, 13, '>')} {pad_ansi(now_col, 7, '>')}   {alarm_txt}")
                continue

            curr_sl  = float(st["current_sl"])
            init_r   = st["initial_risk_amt"]
            raw_legs = st.get("sl_legs")

            if isinstance(raw_legs, str) and raw_legs.strip():
                parsed_legs = json.loads(raw_legs)
                if len(parsed_legs) == 1:
                    l = parsed_legs[0]
                    sl_display = f"{l['qty']:>6.2f}@{CYAN}{l['price']:6.2f}{RESET}"
                else:
                    sl_display = f"{abs(p['net_qty']):>6.2f}@{CYAN}{curr_sl:6.2f}{RESET}*"
            else:
                sl_display = f"{abs(p['net_qty']):>6.2f}@{CYAN}{curr_sl:6.2f}{RESET}"

            # Колонки TP и ЦЕЛ (% / R)
            tp_display = f"{YELLOW}{'---':>13}{RESET}"
            goal_col = f"{YELLOW}{'---':>15}{RESET}"
            raw_tp = st.get("tp_legs")
            if isinstance(raw_tp, str) and raw_tp.strip():
                is_long = float(p["net_qty"]) > 0
                tp_legs = sorted(json.loads(raw_tp), key=lambda x: float(x["price"]), reverse=not is_long)
                if tp_legs:
                    next_tp = tp_legs[0]
                    tp_q, tp_p = float(next_tp["qty"]), float(next_tp["price"])
                    hit = (live_p is not None) and ((live_p >= tp_p) if is_long else (live_p <= tp_p))
                    if hit:
                        tp_display = f"{tp_q:>6.2f}@{GREEN}{BOLD}{tp_p:6.2f}{RESET}"
                        goal_col = f"{GREEN}{BOLD}{tr('ЦЕЛ!', 'HIT!'):>15}{RESET}"
                    else:
                        tp_display = f"{tp_q:>6.2f}@{CYAN}{tp_p:6.2f}{RESET}"
                        move_dir = 1.0 if is_long else -1.0
                        gain_pct = (move_dir * (tp_p - entry_p) / entry_p * 100) if entry_p > 0 else 0.0
                        if init_r and init_r > 0:
                            level_r = (move_dir * (tp_p - entry_p) * abs(float(p["net_qty"]))) / init_r
                            goal_txt = f"{gain_pct:>+5.1f}% / {level_r:>+4.1f}R"
                        else:
                            goal_txt = f"{gain_pct:>+5.1f}%"
                        goal_col = f"{GREEN}{goal_txt:>15}{RESET}"

            # Текущ риск в % (спрямо входа)
            is_long = float(p["net_qty"]) > 0
            move_dir = 1.0 if is_long else -1.0
            sl_pct = (move_dir * (curr_sl - entry_p) / entry_p * 100) if entry_p > 0 else 0.0
            if sl_pct > 0.05:
                risk_pct_col = f"{GREEN}{sl_pct:>+6.1f}%{RESET}"
            elif sl_pct >= -0.05:
                risk_pct_col = f"{GREEN}{'0.0%':>7}{RESET}"
            else:
                risk_pct_col = f"{RED}{sl_pct:>+6.1f}%{RESET}"

            # 1R и текущ отворен риск в пари
            risk_per_share = (entry_p - curr_sl) if is_long else (curr_sl - entry_p)
            open_risk      = max(risk_per_share * abs(p["net_qty"]), 0.0)
            locked_profit  = max(-risk_per_share * abs(p["net_qty"]), 0.0)

            if open_risk == 0:
                locked_r = (locked_profit / init_r) if (init_r and init_r > 0) else 0.0
                risk_col = f"{init_r:>5.2f} ({GREEN}{tr('БЕЗ РИСК', 'RISK-FREE')} +{locked_r:.2f}R{RESET})"
            else:
                risk_col = f"{init_r:>5.2f} ({YELLOW}{open_risk:>5.2f}{RESET})" # {p['currency']}
            
            curr_code = p["currency"] or "USD"
            if open_risk == 0:
                riskfree_cnt += 1
                total_locked_by_curr[curr_code] = total_locked_by_curr.get(curr_code, 0.0) + locked_profit
            else:
                risky_cnt += 1
                total_open_risk_by_curr[curr_code] = total_open_risk_by_curr.get(curr_code, 0.0) + open_risk

            if live_p is not None:
                curr_pnl = (live_p - entry_p) * p["net_qty"] - p["commission"]
            elif p.get("unrealized_pnl") is not None:
                curr_pnl = p["unrealized_pnl"]
            elif p["close_price"] is not None:
                curr_pnl = (p["close_price"] - entry_p) * p["net_qty"] - p["commission"]
            else:
                curr_pnl = None

            if curr_pnl is not None and init_r and init_r > 0:
                curr_r = curr_pnl / init_r
                r_color = GREEN if curr_r >= 0 else RED
                r_col = f"{r_color}{BOLD}{curr_r:>+7.2f}R{RESET}"
            else:
                r_col = f"{'N/A':>7}"

            # Комисионни
            comm_val = float(p.get("commission") or 0.0)
            comm_col = f"{YELLOW}{comm_val:>6.2f}${RESET}"

            print(
                f"{pad_ansi(ticker_col, 6)} "
                f"{open_date} "
                f"{pad_ansi(qty_entry, 13, '>')} "
                f"{pad_ansi(comm_col, 7, '>')} "
                f"{pad_ansi(now_col, 7, '>')}   "
                f"{pad_ansi(sl_display, 13, '>')}   "
                f"{pad_ansi(tp_display, 13, '>')}   "
                f"{pad_ansi(goal_col, 15, '>')}  "
                f"{pad_ansi(risk_pct_col, 7, '>')}  "
                f"{pad_ansi(risk_col, 15, '>')}  "
                f"{pad_ansi(r_col, 7, '>')}"
            )

        print("-" * 129)
        risk_parts = [f"{amt:.2f} {c}" for c, amt in sorted(total_open_risk_by_curr.items())] or ["0.00"]
        locked_parts = [f"+{amt:.2f} {c}" for c, amt in sorted(total_locked_by_curr.items())]
        locked_str = f" | {tr('Заключена печалба по SL', 'Locked profit by SL')}: {GREEN}{', '.join(locked_parts)}{RESET}" if locked_parts else ""
        unprot_str = f" | {RED}{BOLD}⚠️ {unprotected_cnt} {tr('БЕЗ SL!', 'NO SL!')}{RESET}" if unprotected_cnt > 0 else ""
        print(
            f"{BOLD}{tr('Общ отворен риск', 'Total open risk')}: {YELLOW}{', '.join(risk_parts)}{RESET} "
            f"({risky_cnt} {tr('рискови', 'at-risk')} / {riskfree_cnt} {tr('без риск', 'risk-free')}){locked_str}{unprot_str}"
        )  

def handle_report(conn: sqlite3.Connection) -> str | None:
    print(f"{CYAN}{tr('Свързване с IBKR Flex Web Service', 'Connecting to IBKR Flex Web Service')} (Query ID: {report_data['QUERY_ID']})...{RESET}")
    profile = FlexProfile(
        name="Active",
        token=str(report_data["FLEX_TOKEN"]),
        query_id=str(report_data["QUERY_ID"]),
    )
    csv_text = fetch_flex_statement_csv(profile, retries=10, retry_delay=2.0)
    if SAVE_FLEX_DUMP:
        report_path = save_flex_report(csv_text, "FlexReport")
        print(f"{tr('Суровият Flex отчет е запазен', 'Raw Flex report saved')}: {report_path}")

    stmt = parse_flex_csv(csv_text)
    if not stmt.open_positions and not stmt.trades:
        print(f"{YELLOW}{tr('Flex отчетът е празен и не съдържа ClientAccountID. Акаунтът ще бъде създаден автоматично, когато отчетът включи първа сделка или позиция.', 'Flex report is empty and contains no ClientAccountID. The account will be created automatically when the report includes its first trade or position.')}{RESET}")
        return None

    # Синхронизираме акаунтите (account_id, account_alias)
    cur = conn.cursor()
    seen_accounts: set[str] = set()
    for item in (*stmt.trades, *stmt.open_positions):
        acc = item.account_id.strip()
        if not acc:
            continue
        seen_accounts.add(acc)
        alias = item.account_alias.strip() or "Empty"
        cur.execute(
            """
            INSERT INTO accounts(account_id, account_alias) VALUES (?, ?)
            ON CONFLICT(account_id) DO UPDATE SET account_alias = excluded.account_alias
            """,
            (acc, alias),
        )
    conn.commit()

    account_id = select_account(conn, sorted(seen_accounts))

    # Запис на новите изпълнения (само реални инструменти за избрания акаунт, без FX двойки)
    added = 0
    for t in stmt.trades:
        if t.account_id != account_id or "." in t.symbol or t.quantity == 0:
            continue
        dt_iso = t.executed_at.strftime("%Y-%m-%d %H:%M:%S")
        side = t.buy_sell or ("BUY" if t.quantity > 0 else "SELL")
        close_p = float(t.close_price) if t.close_price is not None else None
        cur.execute(
            """
            INSERT OR IGNORE INTO executions
            (exec_id, trade_id, order_id, orig_order_id, symbol, side, qty, price, commission, realized_pnl, dt, currency, account_id, close_price)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                t.exec_id, t.trade_id, t.order_id, t.orig_order_id, t.symbol, side,
                float(t.quantity), float(t.price), abs(float(t.commission)),
                float(t.realized_pnl), dt_iso, t.currency or "N/A", account_id, close_p,
            ),
        )
        if cur.rowcount > 0:
            added += 1
        cur.execute(
            """
            UPDATE executions
            SET currency = ?, close_price = COALESCE(?, close_price)
            WHERE exec_id = ? AND account_id = ?
            """,
            (t.currency or "N/A", close_p, t.exec_id, account_id),
        )

    # Обновяване на snapshot-а с текущите позиции за избрания акаунт
    snapshot_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    cur.execute("DELETE FROM positions_current WHERE account_id = ?", (account_id,))
    position_count = 0
    for p in stmt.open_positions:
        if p.account_id != account_id or p.quantity == 0:
            continue
        position_key = f"{p.currency}:{p.symbol}"
        cur.execute(
            """
            INSERT OR REPLACE INTO positions_current
            (account_id, position_key, conid, currency, symbol, quantity, mark_price,
             open_price, unrealized_pnl, open_datetime, snapshot_at)
            VALUES (?, ?, NULL, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                account_id, position_key, p.currency or "N/A", p.symbol, float(p.quantity),
                float(p.mark_price), float(p.open_price), float(p.unrealized_pnl),
                p.open_datetime, snapshot_at,
            ),
        )
        position_count += 1

    cur.execute(
        "INSERT OR REPLACE INTO position_snapshot_meta(account_id, snapshot_at) VALUES (?, ?)",
        (account_id, snapshot_at),
    )
    conn.commit()

    print(f"{tr('Записани нови изпълнения в', 'New executions saved to')} {DB_PATH}: {BOLD}{added}{RESET}")
    print(f"{tr('Обновени позиции за', 'Updated positions for')} {account_id}: {BOLD}{position_count}{RESET}")
    return account_id

def handle_mode(row_mode: str | None) -> str:
    normalized_mode = row_mode.lower() if row_mode else "o"
    if normalized_mode not in ("r", "р", "d", "д"):
        report_data["FLEX_TOKEN"] = None
        report_data["QUERY_ID"] = None
        return "o"

    cfg_path = os.path.join("cfg", "flex_query_cfg.json")
    try:
        with open(cfg_path, encoding="utf-8") as f:
            flex_query_cfg = json.load(f)
    except FileNotFoundError as err:
        raise FileNotFoundError(
            tr(f"Липсва конфигурационен файл: {cfg_path}", f"Missing configuration file: {cfg_path}")
        ) from err

    group = "real" if normalized_mode in ("r", "р") else "demo"
    try:
        profiles = flex_query_cfg[group]
    except KeyError as err:
        raise KeyError(tr(f"В {cfg_path} липсва секция '{group}'.", f"Missing '{group}' section in {cfg_path}.")) from err

    # Backwards compatibility: a group may be one profile (the original format),
    # or a list of profiles for multiple IBKR accounts / Flex Queries.
    if isinstance(profiles, dict):
        profiles = [profiles]
    if not isinstance(profiles, list) or not profiles:
        raise ValueError(tr(f"Секцията '{group}' трябва да е обект или непразен списък от профили.",
                            f"'{group}' must be an object or a non-empty list of profiles."))
    if len(profiles) > 1:
        print(f"\n{BOLD}{tr('Избери Flex профил:', 'Select Flex profile:')}{RESET}")
        for i, profile in enumerate(profiles, 1):
            print(f"  {i}. {profile.get('name', f'{group} {i}')}")
        while True:
            choice = input(tr("Номер на профил (q за изход): ", "Profile number (q to quit): ")).strip()
            if choice.lower() in ("q", "я"):
                raise SystemExit(0)
            if choice.isdigit() and 1 <= int(choice) <= len(profiles):
                profile = profiles[int(choice) - 1]
                break
            print(tr("Невалиден избор.", "Invalid choice."))
    else:
        profile = profiles[0]
    missing = {"FLEX_TOKEN", "QUERY_ID"} - profile.keys()
    if missing:
        raise ValueError(tr(f"Flex профилът няма настройки: {', '.join(sorted(missing))}.",
                            f"Flex profile is missing settings: {', '.join(sorted(missing))}."))
    report_data["FLEX_TOKEN"] = profile["FLEX_TOKEN"]
    report_data["QUERY_ID"] = str(profile["QUERY_ID"])
    print(f"{CYAN}{tr('Flex профил:', 'Flex profile:')} {profile.get('name', group)} (Query ID: {report_data['QUERY_ID']}){RESET}")

    return normalized_mode

def print_journal_legend() -> None:
    print(f"\n{BOLD}=== {tr('ЛЕГЕНДА И ПАРАМЕТРИ НА IBKR JOURNAL', 'IBKR JOURNAL LEGEND & PARAMETERS')} ==={RESET}")
    print("-" * 92)

    print(f"{BOLD}1. {tr('Режими на работа (-m / --mode)', 'Operation Modes (-m / --mode)')}:{RESET}")
    print(f"  {YELLOW}o{RESET}   : {tr('Офлайн режим (по подразбиране) — чете само локалната SQLite база, без заявки към IBKR', 'Offline mode (default) — reads local SQLite DB only, no IBKR Flex requests')}")
    print(f"  {CYAN}r{RESET}   : {tr('Онлайн (Real) — тегли нов Flex отчет за реалната сметка и обновява позициите', 'Online (Real) — fetches fresh Flex report for live account and updates positions')}")
    print(f"  {CYAN}d{RESET}   : {tr('Онлайн (Demo / Paper) — тегли нов Flex отчет за демо сметката', 'Online (Demo / Paper) — fetches fresh Flex report for paper account')}")

    print(f"\n{BOLD}2. {tr('Управление на Stop Loss, Take Profit и Break-Even (SYMBOL или CAMPAIGN_ID)', 'Stop Loss, Take Profit & Break-Even (SYMBOL or CAMPAIGN_ID)')}:{RESET}")
    print(f"  {GREEN}--sl TARGET SPEC...{RESET} : {tr('Задава/обновява SL (заключва първоначалния 1R риск). Формат: 124.29 или 5@124.29 5@125.78', 'Sets/updates SL (locks initial 1R risk). Format: 124.29 or 5@124.29 5@125.78')}")
    print(f"  {GREEN}--tp TARGET SPEC...{RESET} : {tr('Задава/обновява целеви нива (TP). Формат: 135.00 или 5@135.00 5@142.00', 'Sets/updates Take Profit (TP) legs. Format: 135.00 or 5@135.00 5@142.00')}")
    print(f"  {GREEN}--be TARGET{RESET}         : {tr('Мести текущия SL на нетния вход (avg_entry + комисиони от IBKR) = 0R риск (Break-Even)', 'Moves current SL to net entry (avg_entry + IBKR commissions) = 0R risk (Break-Even)')}")

    print(f"\n{BOLD}3. {tr('Период на статистиката, история и език', 'Statistics Period, History & Display')}:{RESET}")
    print(f"  {CYAN}--from YYYY-MM-DD{RESET}   : {tr('Начална дата за статистиката в хедъра (по подразбиране: 1 януари на текущата година)', 'Start date for header statistics (default: Jan 1 of current year)')}")
    print(f"  {CYAN}--to YYYY-MM-DD{RESET}     : {tr('Крайна дата за статистиката в хедъра (по подразбиране: днес)', 'End date for header statistics (default: today)')}")
    print(f"  {CYAN}--all-time{RESET}          : {tr('Показва статистиката в хедъра за цялата история без ограничение по дата', 'Shows header statistics for all time without date filtering')}")
    print(f"  {CYAN}--closed N|all{RESET}      : {tr('Брой показани затворени кампании в таблицата: 5 (по подразбиране), 0 (скрити) или all', 'Number of closed campaigns shown in table: 5 (default), 0 (hidden), or all')}")
    print(f"  {CYAN}--lang bg|en{RESET}        : {tr('Език на интерфейса (български или английски)', 'Interface display language (Bulgarian or English)')}")
    print(f"  {CYAN}--legend{RESET}            : {tr('Показва тази справка с параметрите и колоните', 'Displays this parameter and column reference')}")

    print(f"\n{BOLD}4. {tr('Обяснение на колоните и метриките', 'Columns & Metrics Reference')}:{RESET}")
    print(f"  {BOLD}CAMPAIGN ID{RESET}         : {tr('Уникален код на сделката (Акаунт_Тикер_Дата_Номер), групиращ всички входове/изходи до 0', 'Unique trade ID (Account_Ticker_Date_Seq) grouping all entries/exits until net 0')}")
    print(f"  {BOLD}BE (Break-Even){RESET}     : {tr('Затворени кампании в зоната ±0.10R (или ±1.50$), изключени от Win Rate сметката', 'Closed campaigns within ±0.10R (or ±1.50$), excluded from Win Rate calculation')}")
    print(f"  {BOLD}КОМИС. / COMM{RESET}       : {tr('Платени комисиони на IBKR (затворени: вход+изход; отворени: натрупани до момента)', 'IBKR commissions paid (closed: entry+exit; open: accrued so far)')}")
    print(f"  {BOLD}1R (РИСК / RISK){RESET}    : {tr('Първоначалният заключен 1R риск; в скоби е текущият отворен риск или БЕЗ РИСК (+R)', 'Initial locked 1R risk; in brackets is current open risk or RISK-FREE (+R)')}")
    print(f"  {BOLD}R-MULT{RESET}              : {tr('Нетен резултат (след комисиони), измерен в единици първоначален риск (1R)', 'Net P/L (after commissions) measured in multiples of initial risk (1R)')}")
    print(f"  {BOLD}ЦЕЛ (% / R){RESET}         : {tr('Разстояние до следващото активно TP стъпало в % и R-множител (ЦЕЛ! при достигане)', 'Distance to next active TP leg in % and R-multiple (HIT! when reached)')}")
    print("-" * 92)

if __name__ == "__main__":
    configure_from_argv(sys.argv)
    parser = argparse.ArgumentParser(description=tr("IBKR суинг търговски журнал", "IBKR swing trading journal"))
    parser.add_argument("--lang", choices=("bg", "en"), default=None, help=tr("език на интерфейса (bg/en)", "display language (bg/en)"))
    parser.add_argument("-m", "--m", "--mode", choices=("o", "r", "d", "о", "р", "д"), default="o",
                        help=tr("режим: o=офлайн, r=реална сметка, d=демо сметка", "mode: o=offline, r=real, d=demo"))
    parser.add_argument("--closed", default="5",
                        help=tr("брой последни затворени кампании: 5 (по подразбиране), 0 (скрити) или all (всички)",
                                "number of recent closed campaigns: 5 (default), 0 (hidden), or all"))
    parser.add_argument("--sl", nargs="+", metavar=("SYMBOL", "SPEC"),
                        help=tr("задай/обнови SL: --sl WMT 124.29 или --sl WMT 5@124.29 5@125.78",
                                "set/update SL: --sl WMT 124.29 or --sl WMT 5@124.29 5@125.78"))
    parser.add_argument("--tp", nargs="+", metavar=("SYMBOL", "SPEC"),
                        help=tr("задай/обнови TP: --tp WMT 125.00 или --tp WMT 5@125.00 5@126.00",
                                "set/update TP: --tp WMT 125.00 or --tp WMT 5@125.00 5@126.00"))
    parser.add_argument("--be", metavar="SYMBOL",
                        help=tr("премести SL на нетния вход (Break-Even + комисиони от IBKR) за отворена позиция",
                                "move SL to net entry (Break-Even + IBKR commissions) for an open position"))
    parser.add_argument("--legend", action="store_true",
                        help=tr("отпечатва двуезична легенда за параметрите и колоните",
                                "print bilingual legend for parameters and columns"))
    
    default_from = f"{datetime.now().year}-01-01"
    default_to = datetime.now().strftime("%Y-%m-%d")

    parser.add_argument("--from", dest="date_from", default=default_from,
                        help=tr(f"начална дата YYYY-MM-DD за статистиката (по подразбиране: {default_from})",
                                f"start date YYYY-MM-DD for statistics (default: {default_from})"))
    parser.add_argument("--to", dest="date_to", default=default_to,
                        help=tr(f"крайна дата YYYY-MM-DD за статистиката (по подразбиране: {default_to})",
                                f"end date YYYY-MM-DD for statistics (default: {default_to})"))
    parser.add_argument("--all-time", action="store_true",
                        help=tr("покажи статистиката за цялата история без ограничение по дата",
                                "show statistics for all time without date filtering"))
    args = parser.parse_args()
    if args.lang:
        set_language(args.lang)

    if args.legend:
        print_journal_legend()
        raise SystemExit(0)
    
    closed_raw = str(args.closed).strip().lower()
    if closed_raw == "all":
        closed_limit: int | None = None
    elif closed_raw.isdigit():
        closed_limit = int(closed_raw)
    else:
        parser.error(tr("--closed приема число (напр. 0, 5) или 'all'.", "--closed accepts a number (e.g. 0, 5) or 'all'."))

    mode = handle_mode(args.m)
    conn = init_db()

    if mode == "o":
        print(f"{YELLOW}{tr('Офлайн режим: използват се само акаунтите, записани в базата.', 'Offline mode: using only accounts already in the database.')}{RESET}")
        account_id = select_account(conn)
    else:
        print(f"{CYAN}{tr('Онлайн режим:', 'Online mode:')} {'real' if mode in ('r', 'р') else 'demo'}{RESET}")
        account_id = handle_report(conn)
        if account_id is None:
            conn.close()
            raise SystemExit(0)

    if args.sl:
        if len(args.sl) < 2:
            parser.error(tr("--sl изисква символ и поне една цена/част (напр. --sl WMT 5@124.29 5@125.78)",
                            "--sl requires a symbol and at least one price/leg (e.g. --sl WMT 5@124.29 5@125.78)"))
        try:
            set_stop_loss(conn, args.sl[0], args.sl[1:], account_id)
        except ValueError as err:
            parser.error(str(err))

    if args.be:
        set_breakeven_stop(conn, args.be, account_id)

    if args.tp:
        if len(args.tp) < 2:
            parser.error(tr("--tp изисква символ и поне една цена/част (напр. --tp WMT 5@125.00 5@126.00)",
                            "--tp requires a symbol and at least one price/leg (e.g. --tp WMT 5@125.00 5@126.00)"))
        try:
            set_take_profit(conn, args.tp[0], args.tp[1:], account_id)
        except ValueError as err:
            parser.error(str(err))

    eff_from = None if args.all_time else args.date_from
    eff_to = None if args.all_time else args.date_to
    print_report(conn, account_id, closed_limit=closed_limit, date_from=eff_from, date_to=eff_to)
