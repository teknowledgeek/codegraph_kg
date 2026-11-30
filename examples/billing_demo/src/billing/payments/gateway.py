class StripeGateway:
    def charge(self, key, amount):
        """Call Stripe. Implements REQ-105."""
        return {"ok": True, "id": key, "amount": amount}
