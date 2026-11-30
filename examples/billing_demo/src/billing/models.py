class Charge:
    __tablename__ = "charges"

    def __init__(self, key, amount):
        self.key = key
        self.amount = amount
