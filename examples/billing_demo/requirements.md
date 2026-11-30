# GOAL-1: Reduce checkout latency
Payments must be fast and never double-charge.

## REQ-104: Support idempotent payment retries
Refines: GOAL-1
Status: Approved
Charges retried with the same key must not be duplicated.
- AC: A duplicate charge with the same idempotency key is ignored
- AC: Retries stop after three attempts

## REQ-105: Integrate with the Stripe gateway
Refines: GOAL-1
Status: Approved
- AC: Charges are sent through the Stripe gateway

## REQ-110: Checkout triggers a payment
Refines: GOAL-1
Status: Approved
- AC: Completing checkout creates a charge

## REQ-120: Support refunds
Status: Draft
- AC: A charge can be refunded in full
