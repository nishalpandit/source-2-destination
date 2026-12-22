"""Zero-dependency Razorpay / UPI order creation, signature verification, and settlement."""

import base64
import hashlib
import hmac
import json
import urllib.error
import urllib.request
from decimal import Decimal

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from .calling_services import RechargeService
from .models import PaymentOrder

RAZORPAY_ORDERS_URL = 'https://api.razorpay.com/v1/orders'


class PaymentGatewayError(Exception):
    """Raised when Razorpay rejects or fails to process an API request."""

    def __init__(self, message, status_code=502, error_code='GATEWAY_ERROR'):
        super().__init__(message)
        self.status_code = status_code
        self.error_code = error_code


def gateway_configured():
    return bool(getattr(settings, 'RAZORPAY_KEY_ID', '').strip() and getattr(settings, 'RAZORPAY_KEY_SECRET', '').strip())


def create_razorpay_order(*, amount_inr, receipt, notes=None, currency='INR'):
    if not gateway_configured():
        raise PaymentGatewayError(
            'Razorpay credentials are not configured in .env.',
            status_code=503,
            error_code='GATEWAY_NOT_CONFIGURED',
        )
    amount_paise = int((Decimal(str(amount_inr)) * 100).quantize(Decimal('1')))
    if amount_paise < 100:
        raise PaymentGatewayError(
            'Online payment amount must be at least ₹1.00.',
            status_code=400,
            error_code='INVALID_AMOUNT',
        )

    payload = json.dumps({
        'amount': amount_paise,
        'currency': currency,
        'receipt': receipt[:40],
        'notes': notes or {},
    }).encode('utf-8')
    creds = f'{settings.RAZORPAY_KEY_ID}:{settings.RAZORPAY_KEY_SECRET}'.encode('utf-8')
    auth_header = base64.b64encode(creds).decode('ascii')

    req = urllib.request.Request(
        RAZORPAY_ORDERS_URL,
        data=payload,
        headers={
            'Authorization': f'Basic {auth_header}',
            'Content-Type': 'application/json',
        },
        method='POST',
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return json.loads(resp.read().decode('utf-8'))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode('utf-8', errors='replace')
        try:
            detail = json.loads(body).get('error', {}).get('description') or body
        except (ValueError, AttributeError):
            detail = body
        raise PaymentGatewayError(
            f'Razorpay rejected order creation: {detail}',
            status_code=502,
            error_code='GATEWAY_REJECTED',
        ) from exc
    except (urllib.error.URLError, TimeoutError, ValueError) as exc:
        raise PaymentGatewayError(
            f'Could not reach Razorpay: {exc}',
            status_code=502,
            error_code='GATEWAY_UNREACHABLE',
        ) from exc


def verify_checkout_signature(*, order_id, payment_id, signature):
    secret = getattr(settings, 'RAZORPAY_KEY_SECRET', '').strip()
    if not (secret and order_id and payment_id and signature):
        return False
    message = f'{order_id}|{payment_id}'.encode('utf-8')
    expected = hmac.new(secret.encode('utf-8'), message, hashlib.sha256).hexdigest()
    return signature.isascii() and hmac.compare_digest(signature, expected)


def verify_webhook_signature(*, raw_body, signature):
    secret = getattr(settings, 'RAZORPAY_WEBHOOK_SECRET', '').strip()
    if not (secret and raw_body is not None and signature):
        return False
    expected = hmac.new(secret.encode('utf-8'), raw_body, hashlib.sha256).hexdigest()
    return signature.isascii() and hmac.compare_digest(signature, expected)


@transaction.atomic
def settle_payment_order(payment_order, payment_id):
    """
    Atomically settle a PaymentOrder exactly once.
    Safe to call concurrently from /api/payments/verify/ and /api/payments/razorpay/webhook/.
    Returns (order, recharge, already_processed).
    """
    order = PaymentOrder.objects.select_for_update().select_related('student', 'school', 'plan').get(pk=payment_order.pk)
    if order.status == 'Paid' and order.recharge_id:
        return order, order.recharge, True

    recharge = RechargeService.process_recharge(
        order.student,
        plan=order.plan,
        amount=order.amount,
        validity_days=order.validity_days,
        plan_type=order.plan_type,
        payment_mode='Razorpay / UPI',
        voucher_ref=order.order_ref,
        payment_reference=payment_id,
    )
    order.status = 'Paid'
    order.gateway_payment_id = payment_id
    order.recharge = recharge
    order.paid_at = timezone.now()
    order.failure_reason = ''
    order.save(update_fields=['status', 'gateway_payment_id', 'recharge', 'paid_at', 'failure_reason'])
    return order, recharge, False
