import re

import argparse
import datetime
import sys

from event_cache import GAP_EVENT_LABELS, get_upcoming_events
from help_prints import GREEN, YELLOW, CYAN, RED, BOLD, RESET, pad_ansi
from i18n import configure_from_argv, tr
from prices import fetch_live_prices_with_bar_directions as fetch_live_prices
from journal_store import JournalStore, TradePlanDTO

DB_FILE = "swing_journal.db"

_NOTE_TAGS = {
    "g": GREEN,
    "y": YELLOW,
    "r": RED,
    "c": CYAN,
}

_NOTE_KEYWORDS = (
    (re.compile(r"\b(REAL|ГОТОВ)\b", re.IGNORECASE), GREEN),
    (re.compile(r"\b(ВНИМАНИЕ|РИСК|PEAD)\b", re.IGNORECASE), YELLOW),
    (re.compile(r"\b(ОТКАЗ|СТОП|INVALID)\b", re.IGNORECASE), RED),
)


def format_note(note: str | None) -> str:
    if not note:
        return ""
    # 1. Заменяме изричните тагове [g]...[/g], [y]...[/y], [r]...[/r], [c]...[/c]
    def _repl_tag(m: re.Match) -> str:
        col = _NOTE_TAGS[m.group(1).lower()]
        return f"{col}{m.group(2)}{RESET}"

    parts = re.split(r"(\[[gyrcGYRC]\].*?\[/[gyrcGYRC]\])", note)
    out = []
    for part in parts:
        if re.fullmatch(r"\[[gyrcGYRC]\].*?\[/[gyrcGYRC]\]", part):
            out.append(re.sub(r"^\[([gyrcGYRC])\](.*?)\[/\1\]$", _repl_tag, part))
        else:
            # 2. В текста извън таговете оцветяваме само ключовите думи
            colored = part
            for pattern, col in _NOTE_KEYWORDS:
                colored = pattern.sub(lambda m, c=col: f"{c}{m.group(0)}{RESET}", colored)
            out.append(colored)
    return "".join(out)

def normalize_type(raw: str | None) -> str | None:
    if not raw:
        return None
    val = raw.strip().upper()
    if val in ("S", "SWING"):
        return "SWING"
    if val in ("L", "LONG", "ETF"):
        return "LONG"
    return val

def add_plan(args) -> None:
    ticker = args.add.upper().strip()
    ptype = normalize_type(args.type) or "SWING"
    entry = float(args.plan)
    qty = int(args.qty)
    sl = float(args.sl) if args.sl is not None else 0.0
    if args.tp is not None:
        tp = float(args.tp)
    elif ptype == "SWING" and sl > 0:
        tp = round(entry + 2.0 * abs(entry - sl), 2)
    else:
        tp = 0.0

    mode = (args.mode or ("R" if ptype == "LONG" else "D")).upper()
    plan_date = args.date or datetime.date.today().isoformat()
    note = args.note or ""
    now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    store = JournalStore()
    new_id = store.create_plan(
        TradePlanDTO(
            id=0,
            plan_date=plan_date,
            ticker=ticker,
            qty=qty,
            entry_price=entry,
            executed_entry_price=None,
            sl_price=sl,
            tp_price=tp,
            mode=mode,
            plan_type=ptype,
            status="PENDING",
            note=note,
            created_at=now_str,
        )
    )

    if ptype == "LONG":
        total_inv = qty * entry
        print(f"{GREEN}{tr('Записан LONG план', 'Saved LONG plan')} #{new_id}:{RESET} {BOLD}{ticker}{RESET} ({mode}) | {qty} @ {entry:.2f} | {tr('Сума', 'Amount')}: {total_inv:,.2f}")
    else:
        risk_per_share = abs(entry - sl)
        risk_pct = (risk_per_share / entry) if entry > 0 else 0.0
        total_1r = qty * risk_per_share
        target_r = ((tp - entry) / risk_per_share) if (risk_per_share > 0 and tp > 0) else 0.0
        print(f"{GREEN}{tr('Записан SWING план', 'Saved SWING plan')} #{new_id}:{RESET} {BOLD}{ticker}{RESET} ({mode}) | {qty} @ {entry:.2f} $ | SL: {sl:.2f} $ | TP: {tp:.2f} $ | 1R: {total_1r:.2f} $ | {tr('Цел', 'Target')}: +{target_r:.1f}R")
        if risk_pct > 0.08:
            print(f"{YELLOW}[{tr('ВНИМАНИЕ: Стопът е по-широк от 8%', 'WARNING: Stop is wider than 8%')} ({risk_pct:.1%})!]{RESET}")


def edit_plan(args) -> None:
    store = JournalStore()
    row = store.get_plan(args.edit)
    if not row:
        print(f"{RED}{tr('Няма план с ID', 'No plan with ID')} {args.edit}{RESET}")
        return

    if (args.sl is not None or args.tp is not None) and row.status != "PENDING":
        print(f"{RED}{tr('--sl и --tp могат да се редактират само за чакащи планове', '--sl and --tp can only be edited for pending plans')}{RESET}")
        return

    qty = int(args.qty) if args.qty is not None else row.qty
    planned_entry = float(args.plan) if args.plan is not None else row.entry_price
    executed_entry = row.executed_entry_price
    if args.entry is not None:
        if row.status != "EXECUTED":
            print(f"{RED}{tr('--entry може да се редактира само за изпълнени планове', '--entry can only be edited for executed plans')}{RESET}")
            return
        executed_entry = float(args.entry)

    sl = float(args.sl) if args.sl is not None else row.sl_price
    ptype = normalize_type(args.type) if args.type is not None else row.plan_type
    if args.tp is not None:
        tp = float(args.tp)
    elif ptype == "SWING" and sl > 0 and (args.plan is not None or args.sl is not None) and row.tp_price > 0:
        tp = round(planned_entry + 2.0 * abs(planned_entry - sl), 2)
    else:
        tp = row.tp_price

    store.update_plan(
        TradePlanDTO(
            id=row.id,
            plan_date=args.date if args.date is not None else row.plan_date,
            ticker=row.ticker,
            qty=qty,
            entry_price=planned_entry,
            executed_entry_price=executed_entry,
            sl_price=sl,
            tp_price=tp,
            mode=args.mode.upper() if args.mode is not None else row.mode,
            plan_type=ptype,
            status=row.status,
            note=args.note if args.note is not None else row.note,
            created_at=row.created_at,
        )
    )
    print(f"{CYAN}{tr('Обновен план', 'Updated plan')} #{args.edit} ({row.ticker} | {ptype}):{RESET} {qty} @ {planned_entry:.2f}")


def purge_plan(plan_id: int) -> None:
    store = JournalStore()
    if store.delete_plan(plan_id):
        print(f"{YELLOW}{tr('Изтрит план', 'Deleted plan')} #{plan_id}{RESET}")
    else:
        print(f"{RED}{tr('Няма план с ID', 'No plan with ID')} {plan_id}{RESET}")

def _build_event_badges(tickers: list[str], within_days: int = 14) -> dict[str, str]:
    if not tickers:
        return {}
    upcoming_raw = get_upcoming_events(tickers, within_days=within_days)
    badges: dict[str, str] = {}
    for sym, items in upcoming_raw.items():
        relevant = [
            (ev, days)
            for ev, days in items
            if ev.label.strip().casefold() in GAP_EVENT_LABELS
        ]
        if not relevant:
            continue
        ev, days = relevant[0]
        tag = "EX-DIV" if "dividend" in ev.label.casefold() else "EARNINGS"
        when_txt = (
            tr("днес", "today")
            if days == 0
            else f"{tr('след', 'in')} {days}{tr('д', 'd')}"
        )
        badges[sym] = f"{tag} {ev.event_date} ({when_txt})"
    return badges

def show_active(mode_filter: str | None = None, type_filter: str | None = None, check_earnings: bool = False) -> None:
    rows = JournalStore().list_plans(status="PENDING", mode=mode_filter, plan_type=type_filter)
    if not rows:
        print(f"\n{YELLOW}{tr('Няма активни планирани сделки (PENDING).', 'No active trade plans (PENDING).')}{RESET}")
        return

    prices = fetch_live_prices([r.ticker for r in rows])
    swing_rows = [r for r in rows if r.plan_type == "SWING"]
    long_rows = [r for r in rows if r.plan_type == "LONG"]
 
    earnings_map: dict[str, str] = (
        _build_event_badges([r.ticker for r in swing_rows], within_days=14)
        if (check_earnings and swing_rows)
        else {}
    )

    if swing_rows and type_filter in (None, "SWING"):
        _print_swing_table(swing_rows, prices, earnings_map=earnings_map)
    if long_rows and type_filter in (None, "LONG"):
        _print_long_table(long_rows, prices)

def _print_long_table(rows: list[TradePlanDTO], prices: dict[str, tuple[float, bool | None]]) -> None:
    print(f"\n{BOLD}=== {tr('ПЛАНИРАНИ LONG / ETF ИНВЕСТИЦИИ (АКТИВНИ: PENDING)', 'PLANNED LONG / ETF INVESTMENTS (ACTIVE: PENDING)')} ==={RESET}")
    sep = "-" * 116
    print(sep)
    hdr = (
        f"{pad_ansi('ID', 3, '>')} | "
        f"{pad_ansi(tr('ДАТА', 'DATE'), 10)} | "
        f"{pad_ansi(tr('ТИКЕР', 'TICKER'), 8)} | "
        f"{pad_ansi(tr('ДЯЛОВЕ', 'QTY'), 6, '>')} | "
        f"{pad_ansi(tr('ЦЕЛ ВХОД', 'LIMIT'), 9, '>')} | "
        f"{pad_ansi(tr('СЕГА', 'NOW'), 8, '>')} | "
        f"{pad_ansi(tr('ДО ВХОД', 'TO LIMIT'), 9, '>')} | "
        f"{pad_ansi(tr('ИНВЕСТИЦИЯ', 'AMOUNT'), 11, '>')} | "
        f"{pad_ansi('R/D', 3)} | "
        f"{pad_ansi(tr('СТАТУС / КОМЕНТАР', 'STATUS / NOTE'), 30)}"
    )
    print(hdr)
    print(sep)

    total_planned = 0.0
    for r in rows:
        t = r.ticker
        entry = float(r.entry_price)
        qty = int(r.qty)
        mode = r.mode
        amount = qty * entry
        total_planned += amount

        quote = prices.get(t)
        if quote is not None:
            curr_p, is_green_bar = quote
            price_color = GREEN if is_green_bar is True else (RED if is_green_bar is False else RESET)
            now_txt = f"{price_color}{curr_p:>8.2f}{RESET}"
            # При LONG купуваме на отстъпка (когато СЕГА <= ЦЕЛ ВХОД)
            diff_pct = (entry - curr_p) / curr_p
            if curr_p <= entry:
                dist_txt = f"{GREEN}{BOLD}{tr('В ЗОНА!', 'IN ZONE!')}{RESET}"
                alert_prefix = f"{GREEN}[ГОТОВ]{RESET} "
            elif abs(diff_pct) <= 0.015:
                dist_txt = f"{YELLOW}{diff_pct:>+8.2%}{RESET}"
                alert_prefix = f"{YELLOW}[БЛИЗО]{RESET} "
            else:
                dist_txt = f"{diff_pct:>+8.2%}"
                alert_prefix = ""
        else:
            now_txt = f"{'---':>8}"
            dist_txt = f"{'---':>9}"
            alert_prefix = ""

        mode_col = CYAN if mode == "R" else YELLOW
        print(
            f"{r.id:>3} | "
            f"{r.plan_date:<10} | "
            f"{BOLD}{pad_ansi(t, 8)}{RESET} | "
            f"{qty:>6} | "
            f"{entry:>9.2f} | "
            f"{now_txt} | "
            f"{pad_ansi(dist_txt, 9, '>')} | "
            f"{amount:>11,.2f} | "
            f"{mode_col}{pad_ansi(mode, 3)}{RESET} | "
            f"{alert_prefix}{format_note(r.note)}"
        )
    print(sep)
    print(f"{BOLD}{tr('Общо планиран капитал (LONG)', 'Total planned capital (LONG)')}: {total_planned:,.2f}{RESET}")

def _print_swing_table(
    rows: list[TradePlanDTO],
    prices: dict[str, tuple[float, bool | None]],
    earnings_map: dict[str, str] | None = None,
) -> None:
    print(f"\n{BOLD}=== {tr('ПЛАНИРАНИ SWING ИДЕИ (АКТИВНИ: PENDING)', 'PLANNED SWING SETUPS (ACTIVE: PENDING)')} ==={RESET}")
    sep = "-" * 134
    print(sep)
    hdr = (
        f"{pad_ansi('ID', 3, '>')} | "
        f"{pad_ansi(tr('ДАТА', 'DATE'), 10)} | "
        f"{pad_ansi(tr('ТИКЕР', 'TICKER'), 7)} | "
        f"{pad_ansi(tr('ОБЕМ', 'QTY'), 4, '>')} | "
        f"{pad_ansi(tr('ВХОД', 'ENTRY'), 8, '>')} | "
        f"{pad_ansi(tr('СЕГА', 'NOW'), 8, '>')} | "
        f"{pad_ansi(tr('ДО ВХОД', 'TO ENTRY'), 9, '>')} | "
        f"{pad_ansi('SL', 8, '>')} | "
        f"{pad_ansi(tr('ЦЕЛ', 'TARGET'), 8, '>')} | "
        f"{pad_ansi(tr('1R (РИСК)', '1R (RISK)'), 9, '>')} | "
        f"{pad_ansi('R-MULT', 6, '>')} | "
        f"{pad_ansi('R/D', 3)} | "
        f"{pad_ansi(tr('СТАТУС / КОМЕНТАР', 'STATUS / NOTE'), 28)}"
    )
    print(hdr)
    print(sep)

    total_capital = 0.0
    total_risk = 0.0
    real_plans_cnt = 0

    for r in rows:
        t = r.ticker
        entry = float(r.entry_price)
        sl = float(r.sl_price)
        tp = float(r.tp_price)
        qty = int(r.qty)
        mode = r.mode

        risk_ps = max(abs(entry - sl), 0.01)
        total_1r = qty * risk_ps
        target_r = ((tp - entry) / risk_ps) if tp > 0 else 0.0
        total_capital += qty * entry
        total_risk += total_1r
        if mode == "R":
            real_plans_cnt += 1

        quote = prices.get(t)
        if quote is not None:
            curr_p, is_green_bar = quote
            price_color = GREEN if is_green_bar is True else (RED if is_green_bar is False else RESET)
            now_txt = f"{price_color}{curr_p:>8.2f}{RESET}"
            diff_pct = (entry - curr_p) / curr_p
            if sl > 0 and curr_p <= sl:
                dist_txt = f"{RED}{tr('ПОД SL!', 'BELOW SL')}{RESET}"
                alert_prefix = f"{RED}[INVALID]{RESET} "
            elif curr_p >= entry:
                dist_txt = f"{GREEN}{BOLD}{tr('ПРОБИВ!', 'TRIGGER!')}{RESET}"
                alert_prefix = f"{GREEN}[ГОТОВ]{RESET} "
            elif diff_pct <= 0.012:
                dist_txt = f"{YELLOW}{diff_pct:>+8.2%}{RESET}"
                alert_prefix = f"{YELLOW}[БЛИЗО]{RESET} "
            else:
                dist_txt = f"{diff_pct:>+8.2%}"
                alert_prefix = ""
        else:
            now_txt = f"{'---':>8}"
            dist_txt = f"{'---':>9}"
            alert_prefix = ""

        if earnings_map and t in earnings_map:
            alert_prefix += f"{RED}[{earnings_map[t]}]{RESET} "

        mode_col = CYAN if mode == "R" else YELLOW
        tp_txt = f"{tp:>8.2f}" if tp > 0 else f"{'---':>8}"
        rmult_txt = f"{GREEN}+{target_r:>4.1f}R{RESET}" if tp > 0 else f"{'---':>6}"

        print(
            f"{r.id:>3} | "
            f"{r.plan_date:<10} | "
            f"{BOLD}{pad_ansi(t, 7)}{RESET} | "
            f"{qty:>4} | "
            f"{entry:>8.2f} | "
            f"{now_txt} | "
            f"{pad_ansi(dist_txt, 9, '>')} | "
            f"{sl:>8.2f} | "
            f"{tp_txt} | "
            f"{total_1r:>7.2f} $ | "
            f"{pad_ansi(rmult_txt, 6, '>')} | "
            f"{mode_col}{pad_ansi(mode, 3)}{RESET} | "
            f"{alert_prefix}{format_note(r.note)}"
        )
    print(sep)
    cap_warn = f" {YELLOW}[!] {tr('Над 4 реални (R) плана!', 'Over 4 real (R) plans!')}{RESET}" if real_plans_cnt > 4 else ""
    print(
        f"{BOLD}{tr('Общо планиран SWING капитал', 'Total planned SWING capital')}: {total_capital:,.2f} $ | "
        f"{tr('Общ 1R риск', 'Total 1R risk')}: {total_risk:,.2f} $ ({len(rows)} {tr('планове', 'plans')}){RESET}{cap_warn}"
    )

def change_status(plan_id: int, new_status: str, executed_entry_price: float | None = None) -> None:
    store = JournalStore()
    row = store.get_plan(plan_id)
    if not row:
        print(f"{RED}{tr('Няма план с ID', 'No plan with ID')} {plan_id}{RESET}")
        return
    if row.status != "PENDING":
        print(f"{RED}{tr('Промяна на статуса е позволена само за чакащи планове', 'Status can only be changed for pending plans')} ({row.status}){RESET}")
        return

    exec_entry = float(executed_entry_price) if executed_entry_price is not None else None
    if new_status == "EXECUTED":
        if exec_entry is None:
            try:
                entered_price = input(f"{tr('Средна цена на изпълнение', 'Average execution price')} [{row.entry_price:.2f}]: ").strip()
            except EOFError:
                print(f"{YELLOW}{tr('Няма вход от терминала; планът не е променен.', 'No terminal input; plan was not changed.')}{RESET}")
                return
            if entered_price:
                try:
                    exec_entry = float(entered_price)
                except ValueError:
                    print(f"{RED}{tr('Невалидна цена', 'Invalid price')}{RESET}")
                    return
            else:
                exec_entry = row.entry_price
    else:
        exec_entry = row.executed_entry_price

    store.update_plan(
        TradePlanDTO(
            id=row.id,
            plan_date=row.plan_date,
            ticker=row.ticker,
            qty=row.qty,
            entry_price=row.entry_price,
            executed_entry_price=exec_entry,
            sl_price=row.sl_price,
            tp_price=row.tp_price,
            mode=row.mode,
            plan_type=row.plan_type,
            status=new_status,
            note=row.note,
            created_at=row.created_at,
        )
    )
    col = GREEN if new_status == "EXECUTED" else YELLOW
    print(f"{col}{tr('План', 'Plan')} #{plan_id} ({row.ticker}) -> {new_status}{RESET}")

def show_history(
    days: int | None = None,
    months: int | None = None,
    all_time: bool = False,
    mode_filter: str | None = None,
    type_filter: str | None = None,
    check_earnings: bool = False,
    include_expired: bool = False,
    expired_only: bool = False,
) -> None:
    since_date: str | None = None
    if all_time:
        period_lbl = tr("цялата история", "all time")
    elif months is not None:
        since_date = (datetime.date.today() - datetime.timedelta(days=months * 30)).isoformat()
        period_lbl = f"{tr('последните', 'last')} {months} {tr('мес.', 'mo.')}"
    else:
        eff_days = days if days is not None else 30
        since_date = (datetime.date.today() - datetime.timedelta(days=eff_days)).isoformat()
        period_lbl = f"{tr('последните', 'last')} {eff_days} {tr('дни', 'days')}"

    rows = JournalStore().list_archived_plans(
        since_date=since_date,
        mode=mode_filter,
        plan_type=type_filter,
    )
    if expired_only:
        rows = [r for r in rows if r.status == "EXPIRED"]
    elif not include_expired:
        rows = [r for r in rows if r.status != "EXPIRED"]
    if not rows:
        print(f"\n{YELLOW}{tr('Няма архивирани планове за', 'No archived plans for')} {period_lbl}.{RESET}")
        return

    exec_tickers = [r.ticker for r in rows if r.status == "EXECUTED"]
    prices = fetch_live_prices(exec_tickers) if exec_tickers else {}

    exec_swing_tickers = [
        r.ticker for r in rows if r.status == "EXECUTED" and r.plan_type == "SWING"
    ]
    event_badges = (
        _build_event_badges(exec_swing_tickers, within_days=14)
        if (check_earnings and exec_swing_tickers)
        else {}
    )

    print(f"\n{BOLD}=== {tr('ИСТОРИЯ НА ПЛАНОВЕТЕ', 'PLANS HISTORY')} ({period_lbl}) ==={RESET}")
    sep = "-" * 155
    print(sep)
    hdr = (
        f"{pad_ansi('ID', 3, '>')} | "
        f"{pad_ansi(tr('ТИП', 'TYPE'), 5)} | "
        f"{pad_ansi(tr('ДАТА', 'DATE'), 10)} | "
        f"{pad_ansi(tr('ТИКЕР', 'TICKER'), 8)} | "
        f"{pad_ansi(tr('ОБЕМ', 'QTY'), 5, '>')} | "
        f"{pad_ansi(tr('ПЛАН', 'PLAN'), 8, '>')} | "
        f"{pad_ansi(tr('ВХОД', 'ENTRY'), 8, '>')} | "
        f"{pad_ansi(tr('СЕГА', 'NOW'), 8, '>')} | "
        f"{pad_ansi('R / %', 7, '>')} | "
        f"{pad_ansi('SL', 8, '>')} | "
        f"{pad_ansi('R/D', 3)} | "
        f"{pad_ansi(tr('СТАТУС', 'STATUS'), 10)} | "
        f"{pad_ansi(tr('КОМЕНТАР', 'NOTE'), 26)}"
    )
    print(hdr)
    print(sep)

    exec_cnt = 0
    exp_cnt = 0
    for r in rows:
        st = r.status
        planned_entry = r.entry_price
        actual_entry = r.executed_entry_price
        entry_for_perf = actual_entry if st == "EXECUTED" and actual_entry is not None else planned_entry
        sl = r.sl_price

        if st == "EXECUTED":
            exec_cnt += 1
            st_txt = f"{GREEN}{st}{RESET}"
            raw_p = prices.get(r.ticker)
            curr_p = raw_p[0] if isinstance(raw_p, tuple) else raw_p
            if curr_p is not None:
                p_col = GREEN if curr_p >= entry_for_perf else RED
                now_txt = f"{p_col}{curr_p:>8.2f}{RESET}"
                if r.plan_type == "SWING" and sl > 0 and abs(entry_for_perf - sl) > 0:
                    r_now = (curr_p - entry_for_perf) / abs(entry_for_perf - sl)
                    perf_txt = f"{p_col}{r_now:>+6.2f}R{RESET}"
                else:
                    pct_now = (curr_p / entry_for_perf - 1.0) if entry_for_perf > 0 else 0.0
                    perf_txt = f"{p_col}{pct_now:>+6.1%}{RESET}"
            else:
                now_txt = f"{'---':>8}"
                perf_txt = f"{'---':>7}"
        else:
            exp_cnt += 1
            st_txt = f"{YELLOW}{st}{RESET}"
            now_txt = f"{'---':>8}"
            perf_txt = f"{'---':>7}"

        ev_prefix = (
            f"{RED}[{event_badges[r.ticker]}]{RESET} "
            if (r.status == "EXECUTED" and r.plan_type == "SWING" and r.ticker in event_badges)
            else ""
        )            

        sl_txt = f"{sl:>8.2f}" if sl > 0 else f"{'---':>8}"
        actual_entry_txt = f"{actual_entry:>8.2f}" if actual_entry is not None else f"{'':>8}"

        print(
            f"{r.id:>3} | "
            f"{pad_ansi(r.plan_type, 5)} | "
            f"{r.plan_date:<10} | "
            f"{BOLD}{pad_ansi(r.ticker, 8)}{RESET} | "
            f"{r.qty:>5} | "
            f"{planned_entry:>8.2f} | "
            f"{actual_entry_txt} | "
            f"{pad_ansi(now_txt, 8, '>')} | "
            f"{pad_ansi(perf_txt, 7, '>')} | "
            f"{sl_txt} | "
            f"{pad_ansi(r.mode, 3)} | "
            f"{pad_ansi(st_txt, 10)} | "
            f"{ev_prefix}{format_note(r.note)}"
        )
    print(sep)
    total = exec_cnt + exp_cnt
    hit_rate = (exec_cnt / total * 100.0) if total > 0 else 0.0
    print(f"{tr('Общо', 'Total')}: {total} | {GREEN}EXECUTED: {exec_cnt} ({hit_rate:.0f}%){RESET} | {YELLOW}EXPIRED: {exp_cnt}{RESET}")

def print_plans_legend() -> None:
    print(f"\n{BOLD}=== {tr('ЛЕГЕНДА И ПАРАМЕТРИ НА PLANS', 'PLANS LEGEND & PARAMETERS')} ==={RESET}")
    print("-" * 92)
    print(f"{BOLD}1. {tr('Управление на планове', 'Plan Management')}:{RESET}")
    print(f"  {GREEN}--add TICKER{RESET}        : {tr('Нов план (изисква --qty, --plan и --sl за SWING)', 'New plan (requires --qty, --plan, and --sl for SWING)')}")
    print(f"  {CYAN}--edit ID{RESET}           : {tr('Редакция на съществуващ план по ID', 'Edit an existing plan by ID')}")
    print(f"  {GREEN}--done ID [--entry]{RESET} : {tr('Маркира чакащ план като EXECUTED (--avg е синоним на --entry)', 'Mark pending plan as EXECUTED (--avg aliases --entry)')}")
    print(f"  {YELLOW}--cancel ID{RESET}         : {tr('Маркира чакащ план като EXPIRED', 'Mark pending plan as EXPIRED')}")
    print(f"  {RED}--purge ID{RESET}          : {tr('Изтрива план без остатък', 'Permanently delete a plan')}")

    print(f"\n{BOLD}2. {tr('Филтри, събития и история', 'Filters, Events & History')}:{RESET}")
    print(f"  {CYAN}-t / --type S|L{RESET}     : {tr('Тип на плана: SWING (S) или LONG / ETF (L)', 'Plan type: SWING (S) or LONG / ETF (L)')}")
    print(f"  {CYAN}-m / --mode R|D{RESET}     : {tr('Режим: R (Real) или D (Demo)', 'Mode: R (Real) or D (Demo)')}")
    print(f"  {CYAN}--check-earnings{RESET}    : {tr('Проверява Earnings Date и Ex-Dividend Date до 14 дни през дневния кеш', 'Checks Earnings Date and Ex-Dividend Date within 14 days via daily cache')}")
    print(f"  {CYAN}--history{RESET}           : {tr('История без EXPIRED планове (--days N, --months N или --all-time)', 'History excluding EXPIRED plans (--days N, --months N, or --all-time)')}")
    print(f"  {CYAN}--expired{RESET}           : {tr('Показва само EXPIRED планове; с --history показва всички архивирани планове', 'Shows only EXPIRED plans; with --history shows all archived plans')}")
    print(f"  {tr('Бележка: --history и --expired не се комбинират с операции за промяна на планове (--add, --edit, --done, --cancel, --purge).', 'Note: --history and --expired cannot be combined with plan-changing actions (--add, --edit, --done, --cancel, --purge).')}")
    print(f"  {CYAN}--legend{RESET}            : {tr('Показва тази справка и излиза', 'Displays this reference and exits')}")

    print(f"\n{BOLD}3. {tr('Цветови тагове в --note', 'Inline Color Tags in --note')}:{RESET}")
    print(f"  • {GREEN}[g]...[/g]{RESET}, {YELLOW}[y]...[/y]{RESET}, {RED}[r]...[/r]{RESET}, {CYAN}[c]...[/c]{RESET}")
    print("-" * 92)

if __name__ == "__main__":
    configure_from_argv(sys.argv)
    parser = argparse.ArgumentParser(description="Swing & Long Trade Plans Manager")
    parser.add_argument("--add", metavar="TICKER", help="Добави нов план за тикер (изисква --plan и --qty)")
    parser.add_argument("--edit", type=int, metavar="ID", help="Редактирай съществуващ план по ID")
    parser.add_argument("-t", "--type", help="Тип на плана: SWING (S) или LONG (L)")
    parser.add_argument("--qty", type=int, help="Брой акции / дялове")
    parser.add_argument("--plan", type=float, help="Желана входна цена (Buy Stop / Limit) — допустимо само при --add и --edit")
    parser.add_argument("--entry", type=float, help="Получена средна входна цена + комисиони — допустимо само при --done и --edit")
    parser.add_argument("--sl", type=float, default=None, help="Планиран Stop Loss (задължителен за SWING)")
    parser.add_argument("--tp", type=float, default=None, help="Целева цена TP (по подразбиране 2R за SWING)")
    parser.add_argument("--date", help="Дата YYYY-MM-DD (по подразбиране днес)")
    parser.add_argument("--note", default=None, help="Коментар към плана")
    parser.add_argument("-m", "--mode", choices=["R", "D", "r", "d"], help="R = Реал, D = Демо")
    parser.add_argument("--done", type=int, metavar="ID", help="Маркирай чакащ план като изпълнен")
    parser.add_argument("--avg", type=float, metavar="ЦЕНА", help="Синоним на --entry при --done")
    parser.add_argument("--cancel", type=int, metavar="ID", help="Маркирай условен план като незадействан (EXPIRED)")
    parser.add_argument("--purge", type=int, metavar="ID", help="Изтрий план от базата без остатък")
    parser.add_argument("--check-earnings", action="store_true", help="Проверява предстоящи отчети (до 14 дни) за чакащите SWING планове")
    parser.add_argument("--history", action="store_true", help="Покажи архивираните планове")
    parser.add_argument("--expired", action="store_true", help="Покажи EXPIRED плановете; с --history включи ги към историята")
    parser.add_argument("--days", type=int, default=None, help="Брой дни назад за --history (по подразбиране 30)")
    parser.add_argument("--months", type=int, default=None, help="Брой месеци назад за --history")
    parser.add_argument("--all-time", action="store_true", help="Покажи цялата история без ограничение по дата")
    parser.add_argument("--legend", action="store_true", help=tr("Показва двуезична легенда и излиза", "Show bilingual legend and exit"))
    
    args = parser.parse_args()

    if args.legend:
        print_plans_legend()
        sys.exit(0)

    history_mode = args.history or args.expired
    mutation_requested = any(
        value is not None
        for value in (args.add, args.edit, args.done, args.cancel, args.purge)
    )
    if history_mode and mutation_requested:
        parser.error("--history/--expired не може да се комбинира с --add, --edit, --done, --cancel или --purge")

    ptype_filter = normalize_type(args.type)

    if args.plan is not None and (args.add is None and args.edit is None):
        parser.error("--plan е допустим само заедно с --add или --edit")
    if args.entry is not None and (args.done is None and args.edit is None):
        parser.error("--entry е допустим само заедно с --done или --edit")
    if args.avg is not None and args.done is None:
        parser.error("--avg е допустим само заедно с --done")

    if args.add:
        ptype_add = ptype_filter or "SWING"
        if args.qty is None or args.plan is None:
            print(f"{RED}{tr('За --add са задължителни --qty и --plan!', '--qty and --plan are required for --add!')}{RESET}")
            sys.exit(1)
        if ptype_add == "SWING" and args.sl is None:
            print(f"{RED}{tr('За SWING план е задължителен --sl!', '--sl is required for a SWING plan!')}{RESET}")
            sys.exit(1)
        add_plan(args)
    elif args.edit is not None:
        edit_plan(args)
    elif args.done is not None:
        exec_price = args.entry if args.entry is not None else args.avg
        change_status(args.done, "EXECUTED", exec_price)
    elif args.cancel is not None:
        change_status(args.cancel, "EXPIRED")
    elif args.purge is not None:
        purge_plan(args.purge)
    elif history_mode:
        show_history(
            args.days,
            args.months,
            args.all_time,
            args.mode,
            ptype_filter,
            check_earnings=args.check_earnings,
            include_expired=args.history and args.expired,
            expired_only=args.expired and not args.history,
        )
    else:
        show_active(args.mode, ptype_filter, check_earnings=args.check_earnings)
