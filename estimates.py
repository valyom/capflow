import argparse
import re
import sys
import numpy as np
import pandas as pd 

from i18n import configure_from_argv, tr
from indicators import add_ma_argument, compute_close_indicators
from portfolio_data import (
    load_portfolio_positions,
    market_values_from_close_prices,
    yahoo_symbol,
)
from prices import fetch_close_history
from trade_store import DEFAULT_DATABASE_PATH #DEFAULT_DATABASE_PATH = Path(__file__).resolve().with_name("trades.sqlite3")

# Стандартни ANSI цветове за Linux/WSL терминал
GREEN  = "\033[92m"
YELLOW = "\033[93m"
RED    = "\033[91m"
CYAN   = "\033[96m"
BOLD   = "\033[1m"
RESET  = "\033[0m"

ANSI_RE = re.compile(r"\033\[[0-9;]*m")


def pad_ansi(text: str, width: int, align: str = "<") -> str:
    visible_len = len(ANSI_RE.sub("", text))
    pad = max(width - visible_len, 0)
    return f"{text}{' ' * pad}" if align == "<" else f"{' ' * pad}{text}"


def color_val(val, good_cond, warn_cond, fmt):
    text = fmt.format(val)
    if good_cond:
        return f"{GREEN}{text}{RESET}"
    elif warn_cond:
        return f"{YELLOW}{text}{RESET}"
    else:
        return f"{RED}{text}{RESET}"


def _simulate_single(ticker: str, amount: float, holdings_eur: dict, base: dict, returns: pd.DataFrame, data: pd.DataFrame, ma_mode: str) -> dict | None:
    if ticker not in data.columns:
        return None
    c_prices = data[ticker].dropna()
    ind = compute_close_indicators(c_prices, ma_mode=ma_mode)
    if ind is None:
        return None

    new_holdings = holdings_eur.copy()
    new_holdings[ticker] = new_holdings.get(ticker, 0.0) + amount

    sub_tickers = list(new_holdings.keys())
    total_val = sum(new_holdings.values())
    weights = np.array([new_holdings[t] / total_val for t in sub_tickers])
    sub_ret = returns[sub_tickers]

    port_ret = sub_ret.dot(weights)
    ann_ret = port_ret.mean() * 252
    ann_vol = port_ret.std() * np.sqrt(252)
    rf = 0.025
    downside = port_ret[port_ret < 0].std() * np.sqrt(252)
    sortino = (ann_ret - rf) / downside if downside > 0 else 0.0
    cum = (1 + port_ret).cumprod()
    max_dd = ((cum - cum.cummax()) / cum.cummax()).min()
    var_95 = total_val * abs(np.percentile(port_ret, 5))

    base_tickers = list(holdings_eur.keys())
    base_weights = np.array([holdings_eur[t] / base["total"] for t in base_tickers])
    base_port_ret = returns[base_tickers].dot(base_weights)
    corr = returns[ticker].corr(base_port_ret)

    return {
        "ticker": ticker,
        "amount": amount,
        "price": float(c_prices.iloc[-1]),
        "ind": ind,
        "corr": float(corr),
        "vol": float(ann_vol),
        "d_vol": float(ann_vol - base["vol"]),
        "sortino": float(sortino),
        "d_sort": float(sortino - base["sortino"]),
        "mdd": float(max_dd),
        "d_mdd": float(max_dd - base["mdd"]),
        "var95": float(var_95),
        "d_var": float(var_95 - base["var95"]),
    }

def _simulate_combo(
    allocations: dict[str, float],
    holdings_eur: dict,
    base: dict,
    returns: pd.DataFrame,
) -> dict:
    new_holdings = holdings_eur.copy()
    for t, amt in allocations.items():
        new_holdings[t] = new_holdings.get(t, 0.0) + amt

    sub_tickers = list(new_holdings.keys())
    total_val = sum(new_holdings.values())
    weights = np.array([new_holdings[t] / total_val for t in sub_tickers])
    sub_ret = returns[sub_tickers]

    port_ret = sub_ret.dot(weights)
    ann_ret = port_ret.mean() * 252
    ann_vol = port_ret.std() * np.sqrt(252)
    rf = 0.025
    downside = port_ret[port_ret < 0].std() * np.sqrt(252)
    sortino = (ann_ret - rf) / downside if downside > 0 else 0.0
    cum = (1 + port_ret).cumprod()
    max_dd = ((cum - cum.cummax()) / cum.cummax()).min()
    var_95 = total_val * abs(np.percentile(port_ret, 5))

    return {
        "total": float(total_val),
        "vol": float(ann_vol),
        "d_vol": float(ann_vol - base["vol"]),
        "sortino": float(sortino),
        "d_sort": float(sortino - base["sortino"]),
        "mdd": float(max_dd),
        "d_mdd": float(max_dd - base["mdd"]),
        "var95": float(var_95),
        "d_var": float(var_95 - base["var95"]),
    }

def _print_comparison_table(results: list[dict], amount: float) -> None:
    if not results:
        return

    # Определяне на победител (зелено) и най-слаб (червено) по всяка метрика
    metrics_cfg = [
        ("corr", False),     # по-ниска корелация = по-добре
        ("vol", False),      # по-ниска волатилност = по-добре
        ("sortino", True),   # по-висок Sortino = по-добре
        ("mdd", True),       # по-висок (по-близо до 0) Max Drawdown = по-добре
        ("var95", False),    # по-нисък VaR = по-добре
    ]

    wins = {r["ticker"]: 0 for r in results}
    best_map: dict[str, set[str]] = {}
    worst_map: dict[str, set[str]] = {}

    for key, higher_is_better in metrics_cfg:
        vals = [r[key] for r in results]
        best_v = max(vals) if higher_is_better else min(vals)
        worst_v = min(vals) if higher_is_better else max(vals)
        best_map[key] = {r["ticker"] for r in results if abs(r[key] - best_v) < 1e-9}
        worst_map[key] = {r["ticker"] for r in results if abs(r[key] - worst_v) < 1e-9 and len(results) > 1}
        for t in best_map[key]:
            wins[t] += 1

    top_wins = max(wins.values())
    low_wins = min(wins.values())

    lbl_w = 24
    col_w = 23
    sep = "-" * (lbl_w + 3 + len(results) * (col_w + 3))

    print(f"\n{BOLD}=== {tr('СРАВНИТЕЛНА СИМУЛАЦИЯ', 'COMPARATIVE SIMULATION')}: +{amount:.0f} EUR ==={RESET}")
    print(sep)

    # Заглавен ред с тикерите
    hdr_cells = [pad_ansi("", lbl_w)]
    for r in results:
        t = r["ticker"]
        short_t = t.split(".")[0]
        if wins[t] == top_wins and top_wins > low_wins:
            t_styled = f"{GREEN}{BOLD}{short_t}{RESET}"
        elif wins[t] == low_wins and top_wins > low_wins:
            t_styled = f"{RED}{BOLD}{short_t}{RESET}"
        else:
            t_styled = f"{BOLD}{short_t}{RESET}"
        hdr_cells.append(pad_ansi(t_styled, col_w))
    print(" | ".join(hdr_cells))
    print(sep)

    def fmt_cell(ticker: str, key: str, text: str) -> str:
        if ticker in best_map[key]:
            styled = f"{GREEN}{text}{RESET}"
        elif ticker in worst_map[key]:
            styled = f"{RED}{text}{RESET}"
        else:
            styled = text
        return pad_ansi(styled, col_w)

    rows = [
        (tr("Цена", "Price"), None, lambda r: pad_ansi(f"{r['price']:.2f} EUR", col_w)),
        (f"vs {results[0]['ind'].lbl50} / {results[0]['ind'].lbl200}", None,
         lambda r: pad_ansi(f"{r['ind'].dist50:+.1%} / {r['ind'].dist200:+.1%}", col_w)),
        (tr("Корелация с портфейла", "Portfolio correlation"), "corr",
         lambda r: fmt_cell(r["ticker"], "corr", f"{r['corr']:.2f}")),
        (tr("Нова волатилност", "New volatility"), "vol",
         lambda r: fmt_cell(r["ticker"], "vol", f"{r['vol']:.2%} ({r['d_vol']:+.2%})")),
        (tr("Нов Sortino Ratio", "New Sortino Ratio"), "sortino",
         lambda r: fmt_cell(r["ticker"], "sortino", f"{r['sortino']:.2f} ({r['d_sort']:+.2f})")),
        (tr("Нов Max Drawdown", "New Max Drawdown"), "mdd",
         lambda r: fmt_cell(r["ticker"], "mdd", f"{r['mdd']:.2%} ({r['d_mdd']:+.2%})")),
        (tr("Нов Дневен VaR (95%)", "New Daily VaR (95%)"), "var95",
         lambda r: fmt_cell(r["ticker"], "var95", f"-{r['var95']:.2f} ({r['d_var']:+.2f})")),
    ]

    for label, _, cell_fn in rows:
        line = [pad_ansi(label, lbl_w)] + [cell_fn(r) for r in results]
        print(" | ".join(line))
    print(sep)


def analyze_portfolio_risk(
    period="1y",
    candidates=None,
    amount=None,
    combo_allocs: dict[str, float] | None = None,
    database_path=DEFAULT_DATABASE_PATH,
    ma_mode="ema",
    section="all",
    client_name: str | None = None,
    account_name: str | None = None,
):
    positions = load_portfolio_positions(
        database_path,
        client_name=client_name,
        account_name=account_name,
    )
    tickers = list(dict.fromkeys(yahoo_symbol(position) for position in positions))
    all_tickers = list(tickers)

    cand_list = [c.strip().upper() for c in (candidates or []) if c and c.strip()]
    for c_t in cand_list:
        if c_t not in all_tickers:
            all_tickers.append(c_t)

    for c_t in (combo_allocs or {}):
        if c_t not in all_tickers:
            all_tickers.append(c_t)

    data = fetch_close_history(all_tickers, period=period, interval="1d", auto_adjust=False)
    if data is None or data.empty:
        raise RuntimeError(tr("Yahoo Finance не върна цени на затваряне за портфейла", "Yahoo Finance returned no closing prices for the portfolio"))

    data = data.dropna()
    if period == "1y" and len(data) < 220:
        print(
            f"{YELLOW}[!] {tr('Забележка: Симулацията използва', 'Note: Simulation uses')} {len(data)} "
            f"{tr('търговски дни (ограничено от най-младия актив).', 'trading days (limited by the youngest asset).')}{RESET}"
        )

    holdings_eur = market_values_from_close_prices(positions, data)
    #tickers = list(holdings_eur)
    returns = data.pct_change().dropna()

    def calc_metrics(sub_holdings):
        sub_tickers = list(sub_holdings.keys())
        total_val = sum(sub_holdings.values())
        weights = np.array([sub_holdings[t] / total_val for t in sub_tickers])
        sub_ret = returns[sub_tickers]

        port_ret = sub_ret.dot(weights)
        ann_ret = port_ret.mean() * 252
        ann_vol = port_ret.std() * np.sqrt(252)

        rf = 0.025
        sharpe = (ann_ret - rf) / ann_vol
        downside = port_ret[port_ret < 0].std() * np.sqrt(252)
        sortino = (ann_ret - rf) / downside

        cum = (1 + port_ret).cumprod()
        max_dd = ((cum - cum.cummax()) / cum.cummax()).min()
        var_95 = total_val * abs(np.percentile(port_ret, 5))

        cov_matrix = sub_ret.cov() * 252
        port_variance = weights.T @ cov_matrix @ weights
        marginal_contrib = cov_matrix @ weights
        risk_contrib = (weights * marginal_contrib) / port_variance

        return {
            "total": total_val, "vol": ann_vol, "sharpe": sharpe,
            "sortino": sortino, "mdd": max_dd, "var95": var_95,
            "rc": dict(zip(sub_tickers, risk_contrib)),
        }
    
    base = calc_metrics(holdings_eur)

    if section in ("all", "risk"):
        c_vol = color_val(base["vol"], base["vol"] <= 0.18, base["vol"] <= 0.22, "{:.2%}")
        c_sharpe = color_val(base["sharpe"], base["sharpe"] >= 1.2, base["sharpe"] >= 0.9, "{:.2f}")
        c_sortino = color_val(base["sortino"], base["sortino"] >= 1.8, base["sortino"] >= 1.2, "{:.2f}")
        c_mdd = color_val(base["mdd"], base["mdd"] >= -0.15, base["mdd"] >= -0.22, "{:.2%}")

        print(f"\n{BOLD}=== {tr('ОЦЕНКА НА РИСКА', 'RISK ASSESSMENT')} ({tr('База', 'Period')}: {period}) ==={RESET}")
        print(f"{tr('Волатилност', 'Volatility'):<14}: {c_vol} | Sharpe: {c_sharpe} | Sortino: {c_sortino}")
        print(f"{'Max Drawdown':<14}: {c_mdd} | {tr('Дневен', 'Daily')} VaR (95%): -{base['var95']:.2f} EUR")
        print(tr("Принос към общия риск по позиции:", "Contribution to total risk by position:"))

        for t, r_pct in base["rc"].items():
            w_pct = holdings_eur[t] / base["total"]
            c_risk = color_val(r_pct, r_pct <= 0.45, r_pct <= 0.65, "{:>6.1%}")
            print(f"  - {t:<8}: {tr('Капитал', 'Capital')} {w_pct:>6.1%} -> {tr('Реален риск', 'Risk contribution')} {c_risk}")

    if cand_list and amount and section in ("all", "simulation"):
        if len(cand_list) == 1:
            c_t = cand_list[0]
            sim = _simulate_single(c_t, amount, holdings_eur, base, returns, data, ma_mode)
            if sim is None:
                print(f"{tr('Недостатъчно данни за индикатори на', 'Insufficient indicator data for')} {c_t}")
                return

            ind = sim["ind"]
            c_corr = color_val(sim["corr"], sim["corr"] < 0.50, sim["corr"] < 0.75, "{:.2f}")
            c_dvol = color_val(sim["d_vol"], sim["d_vol"] < 0, sim["d_vol"] <= 0.005, "{:+.2%}")
            c_dsort = color_val(sim["d_sort"], sim["d_sort"] > 0, sim["d_sort"] >= -0.05, "{:+.2f}")
            c_dmdd = color_val(sim["d_mdd"], sim["d_mdd"] > 0, sim["d_mdd"] >= -0.01, "{:+.2%}")
            c_dvar = color_val(sim["d_var"], sim["d_var"] < 0, sim["d_var"] <= 15, "{:+.2f} EUR")

            is_green = (ind.dist200 > 0) and (-0.04 <= ind.dist50 <= 0.06) and (ind.ma50 > ind.ma200)
            is_yellow = (ind.dist200 > -0.02) and (-0.08 <= ind.dist50 <= 0.12)
            c_ma50 = color_val(ind.dist50, is_green, is_yellow, "{:+.1%}")
            c_ma200 = color_val(ind.dist200, ind.dist200 > 0.02, ind.dist200 > -0.02, "{:+.1%}")

            c_prices = data[c_t].dropna()
            ret_period = (float(c_prices.iloc[-1]) / float(c_prices.iloc[0]) - 1.0) if len(c_prices) >= 2 else 0.0
            c_ret = color_val(ret_period, ret_period > 0.05, ret_period >= 0.0, "{:+.1%}")

            lbl_w = 26
            print(f"\n{BOLD}=== {tr('СИМУЛАЦИЯ', 'SIMULATION')}: +{amount:.0f} EUR {tr('в', 'in')} {c_t} ==={RESET}")
            print(f"{tr('Корелация с портфейла', 'Portfolio correlation'):<{lbl_w}}: {c_corr}")
            print(f"{tr('Тренд на', 'Trend for') + ' ' + c_t:<{lbl_w}}: {tr('Цена', 'Price')} {sim['price']:.2f} | vs {ind.lbl50}: {c_ma50} | vs {ind.lbl200}: {c_ma200}")
            print(f"{tr('Доходност за периода', 'Period return')} ({period}): {c_ret}")
            print(f"{tr('Нова Волатилност', 'New volatility'):<{lbl_w}}: {sim['vol']:.2%} ({c_dvol})")
            print(f"{tr('Нов Sortino Ratio', 'New Sortino Ratio'):<{lbl_w}}: {sim['sortino']:.2f} ({c_dsort})")
            print(f"{tr('Нов Max Drawdown', 'New Max Drawdown'):<{lbl_w}}: {sim['mdd']:.2%} ({c_dmdd})")
            print(f"{tr('Нов Дневен VaR (95%)', 'New Daily VaR (95%)'):<{lbl_w}}: -{sim['var95']:.2f} EUR ({c_dvar})")
        else:
            results = []
            for c_t in cand_list:
                sim = _simulate_single(c_t, amount, holdings_eur, base, returns, data, ma_mode)
                if sim is not None:
                    results.append(sim)
            _print_comparison_table(results, amount)

    if combo_allocs and section in ("all", "simulation"):
        combo_res = _simulate_combo(combo_allocs, holdings_eur, base, returns)
        combo_lbl = " + ".join(f"{t} ({amt:.0f}€)" for t, amt in combo_allocs.items())
        c_dvol = color_val(combo_res["d_vol"], combo_res["d_vol"] < 0, combo_res["d_vol"] <= 0.005, "{:+.2%}")
        c_dsort = color_val(combo_res["d_sort"], combo_res["d_sort"] > 0, combo_res["d_sort"] >= -0.05, "{:+.2f}")
        c_dmdd = color_val(combo_res["d_mdd"], combo_res["d_mdd"] > 0, combo_res["d_mdd"] >= -0.01, "{:+.2%}")
        c_dvar = color_val(combo_res["d_var"], combo_res["d_var"] < 0, combo_res["d_var"] <= 15, "{:+.2f} EUR")
        lbl_w = 26
        print(f"\n{BOLD}=== {tr('КОМБИНИРАНА СИМУЛАЦИЯ', 'COMBINED SIMULATION')}: {combo_lbl} ==={RESET}")
        print(f"{tr('Нов капитал', 'New capital'):<{lbl_w}}: {combo_res['total']:,.2f} EUR")
        print(f"{tr('Нова Волатилност', 'New volatility'):<{lbl_w}}: {combo_res['vol']:.2%} ({c_dvol})")
        print(f"{tr('Нов Sortino Ratio', 'New Sortino Ratio'):<{lbl_w}}: {combo_res['sortino']:.2f} ({c_dsort})")
        print(f"{tr('Нов Max Drawdown', 'New Max Drawdown'):<{lbl_w}}: {combo_res['mdd']:.2%} ({c_dmdd})")
        print(f"{tr('Нов Дневен VaR (95%)', 'New Daily VaR (95%)'):<{lbl_w}}: -{combo_res['var95']:.2f} EUR ({c_dvar})")


if __name__ == "__main__":
    configure_from_argv(sys.argv)
    parser = argparse.ArgumentParser(description=tr("Оценка на портфейлния риск и симулация на кандидати", "Portfolio risk and candidate simulation"))
    parser.add_argument("ticker", nargs="?", help="Candidate ticker, e.g. XDWH.DE")
    parser.add_argument("amount", nargs="?", type=float, help="Candidate amount in EUR")
    parser.add_argument(
        "--tickers",
        nargs="+",
        metavar="TICKER",
        help="Сравнение на до 5 кандидата в таблица (напр. --tickers IE1A.DE XDWS.DE XDWH.DE --amount 2000)",
    )
    parser.add_argument(
        "--combo",
        nargs="+",
        metavar="TICKER:EUR",
        help="Комбинирана симулация на микс от активи (напр. --combo XDWH.DE:3500 XDWS.DE:2200)",
    )
    parser.add_argument(
        "--section",
        choices=("all", "risk", "simulation"),
        default="all",
        help="Кои секции да се отпечатат: all (по подразбиране), risk или simulation",
    )
    parser.add_argument(
        "-a", "--amount",
        dest="opt_amount",
        type=float,
        help="Сума за инвестиране в EUR (напр. --amount 2000)",
    )
    parser.add_argument(
        "-p", "--period",
        default="1y",
        help=tr("Период на историята за yfinance (напр. 6mo, 1y, 2y; по подразбиране: 1y)",
                "History period for yfinance (e.g. 6mo, 1y, 2y; default: 1y)"),
    )
    parser.add_argument("--client", default=None, help=tr("Филтър по клиент", "Filter by client name"))
    parser.add_argument("--account", default=None, help=tr("Филтър по акаунт/брокер", "Filter by account/broker"))
    add_ma_argument(parser)
    args = parser.parse_args()

    cand_tickers: list[str] = []
    sim_amount: float | None = args.opt_amount if args.opt_amount is not None else args.amount
    combo_allocs: dict[str, float] = {}

    if args.combo:
        for item in args.combo:
            if ":" not in item:
                parser.error(tr(
                    f"Невалиден формат '{item}' в --combo. Използвай TICKER:СУМА (напр. XDWH.DE:3500).",
                    f"Invalid format '{item}' in --combo. Use TICKER:AMOUNT (e.g. XDWH.DE:3500).",
                ))
            t_raw, amt_raw = item.split(":", 1)
            t_clean = t_raw.strip().upper()
            try:
                amt_val = float(amt_raw)
            except ValueError:
                parser.error(tr(f"Невалидна сума '{amt_raw}' за {t_clean}.", f"Invalid amount '{amt_raw}' for {t_clean}."))
            if not t_clean or amt_val <= 0:
                parser.error(tr("Тикерът и сумата в --combo трябва да са валидни и положителни.", "Ticker and amount in --combo must be valid and positive."))
            combo_allocs[t_clean] = combo_allocs.get(t_clean, 0.0) + amt_val

    if args.tickers:
        cand_tickers = list(args.tickers)
        if sim_amount is None and cand_tickers:
            try:
                sim_amount = float(cand_tickers[-1])
                cand_tickers.pop()
            except ValueError:
                pass

        if len(cand_tickers) > 5:
            parser.error(tr("--tickers поддържа максимум 5 тикера.", "--tickers supports a maximum of 5 tickers."))

        if sim_amount is None and args.ticker is not None:
            try:
                sim_amount = float(args.ticker)
            except ValueError:
                pass

        if not cand_tickers or sim_amount is None:
            parser.error(tr(
                "Подай тикери и сума в EUR (напр. --tickers IE1A.DE XDWS.DE --amount 2000).",
                "Provide tickers and an EUR amount (e.g. --tickers IE1A.DE XDWS.DE --amount 2000).",
            ))
    elif args.ticker:
        cand_tickers = [args.ticker]

    analyze_portfolio_risk(
        period="1y",
        candidates=cand_tickers,
        amount=sim_amount,
        combo_allocs=combo_allocs or None,
        ma_mode=args.ma,
        section=args.section,
        client_name=args.client,
        account_name=args.account,
    )

