from datetime import datetime
from decimal import Decimal
from inv import Invetsment

class InvetsmentInBond(Invetsment):
    def __init__(
        self,
        at: datetime,
        price: Decimal,
        amount: Decimal,
        maturity: Decimal | None,
        ytm: Decimal,
        duration: Decimal,
    ):
        super().__init__(at, price, amount)
        self.maturity = maturity
        self.ytm = ytm
        self.duration = duration