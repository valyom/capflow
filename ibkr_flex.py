from __future__ import annotations

import csv
import json
import time
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

DEFAULT_FLEX_CFG_PATH = Path(__file__).resolve().parent / "cfg" / "flex_query_cfg.json"
FLEX_BASE_URL = "/".join([
    "https://interactivebrokers.com",
    "AccountManagement",
    "FlexWebService",
])
@dataclass(frozen=True)
class FlexProfile:
    name: str
    token: str
    query_id: str
    env: str = "real"


@dataclass(frozen=True)
class FlexTrade:
    account_id: str
    account_alias: str
    exec_id: str
    order_id: str
    trade_id: str
    symbol: str
    description: str
    isin: str
    exchange: str
    currency: str
    fx_rate_to_base: Decimal
    executed_at: datetime
    buy_sell: str
    quantity: Decimal
    price: Decimal
    proceeds: Decimal
    commission: Decimal
    net_cash: Decimal
    realized_pnl: Decimal
    level_of_detail: str
    orig_order_id: str = ""
    close_price: Decimal | None = None


@dataclass(frozen=True)
class FlexOpenPosition:
    account_id: str
    account_alias: str
    symbol: str
    description: str
    isin: str
    currency: str
    fx_rate_to_base: Decimal
    quantity: Decimal
    open_price: Decimal
    mark_price: Decimal
    position_value: Decimal
    unrealized_pnl: Decimal
    open_datetime: str


@dataclass(frozen=True)
class FlexCashTx:
    account_id: str
    transaction_id: str
    symbol: str
    description: str
    currency: str
    fx_rate_to_base: Decimal
    executed_at: datetime
    tx_type: str
    amount: Decimal


@dataclass
class FlexStatement:
    trades: list[FlexTrade] = field(default_factory=list)
    open_positions: list[FlexOpenPosition] = field(default_factory=list)
    cash_transactions: list[FlexCashTx] = field(default_factory=list)


def load_flex_profiles(
    cfg_path: str | Path = DEFAULT_FLEX_CFG_PATH,
    env: str = "real",
) -> list[FlexProfile]:
    path = Path(cfg_path)
    if not path.exists():
        raise FileNotFoundError(f"Flex config file not found: {path}")
    raw = json.loads(path.read_text(encoding="utf-8"))
    entries = raw.get(env, [])
    if isinstance(entries, dict):
        entries = [entries]
    profiles: list[FlexProfile] = []
    for idx, item in enumerate(entries, start=1):
        token = str(item.get("FLEX_TOKEN") or item.get("token") or "").strip()
        query_id = str(item.get("QUERY_ID") or item.get("query_id") or "").strip()
        if token and query_id:
            profiles.append(
                FlexProfile(
                    name=str(item.get("name") or f"{env.upper()}_{idx}"),
                    token=token,
                    query_id=query_id,
                    env=env,
                )
            )
    return profiles


def select_flex_profile(
    cfg_path: str | Path = DEFAULT_FLEX_CFG_PATH,
    env: str = "real",
    profile_name: str | None = None,
) -> FlexProfile:
    profiles = load_flex_profiles(cfg_path, env=env)
    if not profiles:
        raise ValueError(f"No valid Flex profiles found for '{env}' in {cfg_path}")
    if profile_name:
        match = next((p for p in profiles if profile_name.casefold() in p.name.casefold()), None)
        if not match:
            avail = ", ".join(p.name for p in profiles)
            raise ValueError(f"Flex profile '{profile_name}' not found. Available: {avail}")
        return match
    return profiles[-1]

def fetch_flex_statement_csv(
    profile: FlexProfile,
    retries: int = 10,
    retry_delay: float = 2.0,
) -> str:
    headers = {"User-Agent": "Python-IBKR-Journal/1.0"}
    req_url = f"{FLEX_BASE_URL}/SendRequest?t={profile.token}&q={profile.query_id}&v=3"
    req = urllib.request.Request(req_url, headers=headers)
    with urllib.request.urlopen(req, timeout=20) as resp:
        req_xml = resp.read()

    root = ET.fromstring(req_xml)
    if root.findtext("Status") != "Success":
        code = root.findtext("ErrorCode") or ""
        msg = root.findtext("ErrorMessage") or "Unknown error"
        raise RuntimeError(f"IBKR Flex SendRequest failed [{code}]: {msg}")

    ref_code = root.findtext("ReferenceCode")
    stmt_url = f"{FLEX_BASE_URL}/GetStatement?q={ref_code}&t={profile.token}&v=3"

    for attempt in range(retries):
        time.sleep(retry_delay)
        stmt_req = urllib.request.Request(stmt_url, headers=headers)
        with urllib.request.urlopen(stmt_req, timeout=25) as stmt_resp:
            raw_bytes = stmt_resp.read()
        text = raw_bytes.decode("utf-8-sig")
        if text.lstrip().startswith("<"):
            if "<Status>Warn</Status>" in text or "Statement generation in progress" in text:
                if attempt < retries - 1:
                    continue
            err_root = ET.fromstring(raw_bytes)
            err_code = err_root.findtext("ErrorCode") or ""
            if err_code == "1019" and attempt < retries - 1:
                continue
            err_msg = err_root.findtext("ErrorMessage") or "Statement generation failed"
            raise RuntimeError(f"IBKR Flex GetStatement failed [{err_code}]: {err_msg}")
        return text

    raise RuntimeError("IBKR Flex GetStatement timed out while generating report.")

def _parse_ibkr_dt(raw_dt: str) -> datetime:
    cleaned = raw_dt.strip().replace(";", "T")
    if "T" in cleaned:
        dt = datetime.fromisoformat(cleaned)
    else:
        dt = datetime.fromisoformat(f"{cleaned}T00:00:00")
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def _dec(val: str | None, default: str = "0") -> Decimal:
    cleaned = (val or "").strip()
    return Decimal(cleaned) if cleaned else Decimal(default)


def parse_flex_csv(csv_text: str) -> FlexStatement:
    stmt = FlexStatement()
    section_headers: list[str] = []
    section_type: str = ""

    for row in csv.reader(csv_text.splitlines()):
        if not row:
            continue
        if row[0] == "ClientAccountID":
            section_headers = row
            if "TradePrice" in row:
                section_type = "TRADES"
            elif "MarkPrice" in row or "OpenPrice" in row:
                section_type = "POSITIONS"
            elif "Type" in row and "Amount" in row:
                section_type = "CASH"
            else:
                section_type = ""
            continue

        if not section_headers or len(row) != len(section_headers) or not section_type:
            continue

        rec = dict(zip(section_headers, row))
        acc_id = (rec.get("ClientAccountID") or "").strip()
        acc_alias = (rec.get("AccountAlias") or "").strip()

        if section_type == "TRADES":
            lvl = (rec.get("LevelOfDetail") or "").strip()
            if lvl not in ("EXECUTION", ""):
                continue
            symbol = (rec.get("Symbol") or "").strip()
            dt_str = (rec.get("DateTime") or "").strip()
            exec_id = (rec.get("IBExecID") or rec.get("TradeID") or "").strip()
            if not symbol or not dt_str or not exec_id:
                continue
            stmt.trades.append(
                FlexTrade(
                    account_id=acc_id,
                    account_alias=acc_alias,
                    exec_id=exec_id,
                    order_id=(rec.get("IBOrderID") or "").strip(),
                    trade_id=(rec.get("TradeID") or "").strip(),
                    symbol=symbol,
                    description=(rec.get("Description") or symbol).strip(),
                    isin=(rec.get("ISIN") or "").strip(),
                    exchange=(rec.get("Exchange") or "").strip().upper(),
                    currency=(rec.get("CurrencyPrimary") or "EUR").strip().upper(),
                    fx_rate_to_base=_dec(rec.get("FXRateToBase"), "1"),
                    executed_at=_parse_ibkr_dt(dt_str),
                    buy_sell=(rec.get("Buy/Sell") or "").strip().upper(),
                    quantity=_dec(rec.get("Quantity")),
                    price=_dec(rec.get("TradePrice")),
                    proceeds=_dec(rec.get("Proceeds")),
                    commission=_dec(rec.get("IBCommission")),
                    net_cash=_dec(rec.get("NetCash")),
                    realized_pnl=_dec(rec.get("FifoPnlRealized")),
                    orig_order_id=(rec.get("OrigOrderID") or "").strip(),
                    close_price=_dec(rec["ClosePrice"]) if (rec.get("ClosePrice") or "").strip() else None,
                    level_of_detail=lvl,
                )
            )
        elif section_type == "POSITIONS":
            symbol = (rec.get("Symbol") or "").strip()
            if not symbol:
                continue
            stmt.open_positions.append(
                FlexOpenPosition(
                    account_id=acc_id,
                    account_alias=acc_alias,
                    symbol=symbol,
                    description=(rec.get("Description") or symbol).strip(),
                    isin=(rec.get("ISIN") or "").strip(),
                    currency=(rec.get("CurrencyPrimary") or "EUR").strip().upper(),
                    fx_rate_to_base=_dec(rec.get("FXRateToBase"), "1"),
                    quantity=_dec(rec.get("Quantity")),
                    open_price=_dec(rec.get("OpenPrice")),
                    mark_price=_dec(rec.get("MarkPrice")),
                    position_value=_dec(rec.get("PositionValue")),
                    unrealized_pnl=_dec(rec.get("FifoPnlUnrealized")),
                    open_datetime=(rec.get("OpenDateTime") or "").strip(),
                )
            )
        elif section_type == "CASH":
            symbol = (rec.get("Symbol") or "").strip()
            dt_str = (rec.get("Date/Time") or rec.get("DateTime") or rec.get("ReportDate") or "").strip()
            tx_id = (rec.get("TransactionID") or rec.get("ActionID") or "").strip()
            if not dt_str:
                continue
            stmt.cash_transactions.append(
                FlexCashTx(
                    account_id=acc_id,
                    transaction_id=tx_id or f"{acc_id}_{dt_str}_{symbol}_{rec.get('Amount', '0')}",
                    symbol=symbol,
                    description=(rec.get("Description") or "").strip(),
                    currency=(rec.get("CurrencyPrimary") or "EUR").strip().upper(),
                    fx_rate_to_base=_dec(rec.get("FXRateToBase"), "1"),
                    executed_at=_parse_ibkr_dt(dt_str),
                    tx_type=(rec.get("Type") or "").strip(),
                    amount=_dec(rec.get("Amount")),
                )
            )
    return stmt


def load_flex_statement(
    source: str | Path | None = None,
    cfg_path: str | Path = DEFAULT_FLEX_CFG_PATH,
    env: str = "real",
    profile_name: str | None = None,
) -> FlexStatement:
    if source is not None:
        csv_text = Path(source).read_text(encoding="utf-8-sig")
    else:
        profile = select_flex_profile(cfg_path=cfg_path, env=env, profile_name=profile_name)
        csv_text = fetch_flex_statement_csv(profile)
    return parse_flex_csv(csv_text)