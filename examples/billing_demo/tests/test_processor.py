from billing.payments.processor import PaymentProcessor


def test_duplicate_charge_ignored():
    """Verifies REQ-104."""
    p = PaymentProcessor()
    first = p.chargeWithRetry("k1", 100)
    assert p.chargeWithRetry("k1", 100) is first
