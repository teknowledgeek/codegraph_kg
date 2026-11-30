"""Payment processing."""
from billing.models import Charge
from billing.payments.gateway import StripeGateway


class PaymentProcessor:
    def __init__(self, gateway=None):
        self.gateway = gateway or StripeGateway()
        self._seen = {}

    def chargeWithRetry(self, key, amount, retries=3):
        """Charge with an idempotency key. Implements REQ-104."""
        if key in self._seen:
            return self._seen[key]
        for _ in range(retries):
            result = self.gateway.charge(key, amount)
            if result.get("ok"):
                self._seen[key] = result
                self.record(key, amount)
                return result
        raise RuntimeError("charge failed")

    def record(self, key, amount):
        Charge(key=key, amount=amount)
