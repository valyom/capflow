from decimal import Decimal
from etf import ETF

class EUNL(ETF):
    ISIN = "IE00B4L5Y983"

    def __init__(self, price: Decimal):
        super().__init__(
            name="ISHARES CORE MSCI WORLD UCITS ETF",
            ter=0.20,
            isin=self.ISIN,
            ticker="EUNL",
            price=price,
        )
