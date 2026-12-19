from decimal import Decimal
from datetime import date, datetime, timedelta

from inv import Invetsment
from inv_bond import InvetsmentInBond
from trade_store import get_trades
from termcolor import colored

class ETF:
    def __init__(
        self,
        name: str,
        ter: Decimal | float | None,
        isin: str,
        ticker: str,
        price: Decimal,
        ytm: Decimal | None = None,
        duration: Decimal | None = None,
    ):
        self.name: str = name.strip()
        self.isin: str = isin
        self.ticker: str = ticker.capitalize()
        self.ter = Decimal(str(ter)) if ter is not None else None
        self.ytm = Decimal(str(ytm)) if ytm is not None else None
        self.duration = Decimal(str(duration)) if duration is not None else None

        self.price:Decimal = Decimal(price)
        self.shares:Decimal = Decimal(0.0)
        self.avg:Decimal = Decimal(0.0)
        self.all_investments:list = []
        self._load_trades()

    def _load_trades(self) -> None:
        for trade in get_trades(self.isin):
            if trade.shares > 0:
                self.buy(
                    trade.executed_at,
                    trade.price_per_share,
                    trade.shares,
                    total=trade.total,
                )
            else:
                self.sell(
                    trade.executed_at,
                    trade.price_per_share,
                    -trade.shares,
                    total=trade.total,
                )

    def buy(
        self, at: datetime, price: Decimal, amount: Decimal, total: Decimal | None = None
    ):
        if self.ytm is not None and self.duration is not None:
            inv = InvetsmentInBond(
                at,
                price,
                amount,
                maturity=None,
                ytm=self.ytm,
                duration=self.duration,
            )
        else:
            inv = Invetsment(at, price, amount)
        self.all_investments.append(inv)
        curr_invested = self.invested()
        self.shares += amount

        self.avg = (curr_invested + price * amount)/self.shares
        
    def sell(
        self, at: datetime, price: Decimal, amount: Decimal, total: Decimal | None = None
    ):
        inv = Invetsment(at, price, -amount)
        self.all_investments.append(inv)
        self.shares -= amount

    def capitalization(self)->Decimal:
        return self.price * self.shares

    def invested(self)->Decimal:
        return self.avg * self.shares

    def price_gain(self) -> float:
        return self.price-self.avg
    
    def unrealized(self)->Decimal:
        return self.price_gain()*self.shares

    def profit(self):
         return self.unrealized().__float__()/self.invested().__float__() if self.shares > 0 else 0.

    def _expected_profit(self) -> str:
        if self.ytm is None or self.duration is None or self.ter is None:
            return ""

        hundred = Decimal(100)
        ter = self.ter
        lines = []
        for investment in self.all_investments:
            if not isinstance(investment, InvetsmentInBond):
                continue
            expected_return = (investment.ytm - ter) * investment.duration
            current_return = (self.price / investment.price - 1) * hundred
            difference = current_return - expected_return
            color = "green" if difference > 0 else "red"
            investment_date = (
                investment.at.date()
                if isinstance(investment.at, datetime)
                else investment.at
            )
            maturity_date = investment_date + timedelta(
                days=int(investment.duration * Decimal(365))
            )
            lines.append(
                f"{' ':50s}\t - {colored(f'{difference:.2f}%', color)} to expected. "
                f"Bought: {investment.at} "
                f"({investment.amount:.2f}*{investment.price:.2f}), "
                f"duration to {maturity_date}"
            )
        return "\n".join(lines)

    def _maturity(self) -> date | None:
        if self.duration is None:
            return None
        investment_dates = [
            investment.at.date()
            if isinstance(investment.at, datetime)
            else investment.at
            for investment in self.all_investments
            if isinstance(investment, InvetsmentInBond) and investment.amount > 0
        ]
        if not investment_dates:
            return None
        return min(investment_dates) + timedelta(days=int(self.duration * Decimal(365)))

    def _ytm_net(self) -> Decimal | None:
        if self.ytm is None or self.ter is None:
            return None
        return (self.ytm - self.ter) / Decimal(100)

    def _ytm_gross(self) -> Decimal | None:
        if self.ytm is None:
            return None
        return self.ytm / Decimal(100)

    def _duration(self) -> Decimal | None:
        return self.duration

    def list_investments(self):
        lines = []
        for inv in self.all_investments:
            lines.append(f"{inv.at} {inv.price:.2f} {inv.amount:.2f}")
        return "\n".join(lines)
    
    def __str__(self):
        return f"{self.name:50s}: {self.capitalization():8.2f} {self.price:8.2f} {self.avg:8.2f} {self.shares:12.8f} {self.avg * self.shares:8.2f} {self.unrealized():8.2f} {self.profit()*100.0:5.2f}"
