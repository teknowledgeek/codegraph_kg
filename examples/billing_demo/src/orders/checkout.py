from billing.payments.processor import PaymentProcessor


def checkout(cart_total, key):
    # Implements REQ-110
    return PaymentProcessor().chargeWithRetry(key, cart_total)
