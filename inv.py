from datetime import datetime
from decimal import Decimal


class Invetsment:
    def __init__(self, at:datetime, price:Decimal, amount:Decimal):
        self.at = at
        self.price = price
        self.amount = amount

    def __str__(self):
        return f"{self.at} {self.price:.2f} {self.amount:.2f}"