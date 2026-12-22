import hashlib
import hmac
import json
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone

from .device_access import token_digest
from .models import FinancialTransaction, Franchise, KioskDevice, PaymentOrder, RechargePlan, School, Student, StudentRecharge


RZP_SETTINGS = {
    'RAZORPAY_KEY_ID': 'rzp_test_unitkey123',
    'RAZORPAY_KEY_SECRET': 'unit_secret_456',
    'RAZORPAY_WEBHOOK_SECRET': 'unit_webhook_secret_789',
}


def _checkout_sig(order_id, payment_id, secret='unit_secret_456'):
    return hmac.new(secret.encode(), f'{order_id}|{payment_id}'.encode(), hashlib.sha256).hexdigest()


def _webhook_sig(raw_body, secret='unit_webhook_secret_789'):
    return hmac.new(secret.encode(), raw_body, hashlib.sha256).hexdigest()


@override_settings(**RZP_SETTINGS)
class RazorpayPaymentTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.hq = User.objects.create_superuser('pay-hq')
        self.partner_user = User.objects.create_user('pay-fr')
        self.other_partner_user = User.objects.create_user('pay-fr-other')
        self.franchise = Franchise.objects.create(user=self.partner_user, code='PAY-FR1', name='Pay Franchise', status='Active')
        self.other_franchise = Franchise.objects.create(user=self.other_partner_user, code='PAY-FR2', name='Other Franchise', status='Active')
        self.school = School.objects.create(code='PAY-SCH', name='Pay School', franchise=self.franchise, status='Active')
        self.student = Student.objects.create(
            code='PAY-STU-1', calling_code='7101', school=self.school, name='Pay Student',
            guardian_name='Parent One', primary_phone='+919810100111', pin='1234', status='Active',
            session_started_at=timezone.now(),
        )
        self.device_token = 'razorpay-test-device-token-1234567890'
        self.session_token = 'SESS-razorpay-test-12345'
        self.device = KioskDevice.objects.create(
            device_id='PAY-KIOSK-1', school=self.school, name='Pay Kiosk',
            assigned_student=self.student, api_token_digest=token_digest(self.device_token),
        )
        self.student.active_session_token = self.session_token
        self.student.session_device_id = self.device.device_id
        self.student.save(update_fields=['active_session_token', 'session_device_id'])
        self.plan = RechargePlan.objects.create(
            code='PAY-PLAN-100', name='Talktime 100', school=self.school,
            plan_type='pay_per_minute', price=Decimal('100.00'), status='Active',
        )
        self.val_plan = RechargePlan.objects.create(
            code='PAY-VAL-30', name='Validity 30', school=self.school,
            plan_type='validity', price=Decimal('199.00'), validity_days=30, status='Active',
        )

    def _post_json(self, url, data, **headers):
        return self.client.post(url, json.dumps(data), content_type='application/json', **headers)

    def _android_headers(self):
        return {
            'HTTP_AUTHORIZATION': f'Bearer {self.session_token}',
            'HTTP_X_DEVICE_TOKEN': self.device_token,
        }

    @override_settings(RAZORPAY_KEY_ID='', RAZORPAY_KEY_SECRET='')
    def test_create_order_returns_503_when_keys_missing(self):
        res = self._post_json('/api/payments/create-order/', {
            'student_code': self.student.code, 'plan_code': self.plan.code,
        }, **self._android_headers())
        self.assertEqual(res.status_code, 503)
        self.assertEqual(res.json()['error'], 'GATEWAY_NOT_CONFIGURED')

    def test_auth_and_cross_franchise_guards(self):
        # Unauthenticated
        unauth_plans = self.client.get(f'/api/payments/plans/?student_code={self.student.code}')
        self.assertEqual(unauth_plans.status_code, 401)

        unauth = self._post_json('/api/payments/create-order/', {
            'student_code': self.student.code, 'plan_code': self.plan.code,
        })
        self.assertEqual(unauth.status_code, 401)

        # Authenticated Android client lists all plans & filtered plans
        all_plans = self.client.get(
            f'/api/payments/plans/?student_code={self.student.code}',
            **self._android_headers(),
        )
        self.assertEqual(all_plans.status_code, 200)
        self.assertEqual({p['plan_code'] for p in all_plans.json()['plans']}, {self.plan.code, self.val_plan.code})

        ppm_only = self.client.get(
            f'/api/payments/plans/?student_code={self.student.code}&plan_type=pay_per_minute',
            **self._android_headers(),
        )
        self.assertEqual([p['plan_code'] for p in ppm_only.json()['plans']], [self.plan.code])

        # Other franchise cannot create order for foreign student
        self.client.force_login(self.other_partner_user)
        forbidden = self._post_json('/api/payments/create-order/', {
            'student_code': self.student.code, 'plan_code': self.plan.code,
        })
        self.assertEqual(forbidden.status_code, 403)

    @patch('Source2Destination.payment_gateway.urllib.request.urlopen')
    def test_android_create_order_verify_and_idempotent_webhook(self, mock_urlopen):
        mock_urlopen.return_value.__enter__.return_value.read.return_value = json.dumps({
            'id': 'order_TEST123456', 'amount': 10000, 'currency': 'INR',
        }).encode('utf-8')

        # Step 1: Create order via Android Bearer + X-Device-Token
        create_res = self._post_json('/api/payments/create-order/', {
            'student_code': self.student.code, 'plan_code': self.plan.code,
        }, **self._android_headers())
        self.assertEqual(create_res.status_code, 200, create_res.content)
        body = create_res.json()
        self.assertEqual(body['order_id'], 'order_TEST123456')
        self.assertEqual(body['amount_paise'], 10000)
        self.assertEqual(body['key_id'], 'rzp_test_unitkey123')
        self.assertEqual(PaymentOrder.objects.count(), 1)

        # Tampered signature must return 401 and NOT credit student
        bad_verify = self._post_json('/api/payments/verify/', {
            'razorpay_order_id': 'order_TEST123456',
            'razorpay_payment_id': 'pay_TEST999',
            'razorpay_signature': 'deadbeef',
        }, **self._android_headers())
        self.assertEqual(bad_verify.status_code, 401)
        self.student.refresh_from_db()
        self.assertEqual(self.student.wallet_balance, Decimal('0.00'))

        # Valid signature settles order and credits student
        sig = _checkout_sig('order_TEST123456', 'pay_TEST999')
        verify_res = self._post_json('/api/payments/verify/', {
            'razorpay_order_id': 'order_TEST123456',
            'razorpay_payment_id': 'pay_TEST999',
            'razorpay_signature': sig,
        }, **self._android_headers())
        self.assertEqual(verify_res.status_code, 200, verify_res.content)
        vdata = verify_res.json()
        self.assertFalse(vdata['already_processed'])
        self.assertEqual(vdata['seconds_added'], 6000)
        self.assertEqual(vdata['wallet_balance'], 100.0)

        self.student.refresh_from_db()
        self.assertEqual(self.student.wallet_balance, Decimal('100.00'))
        self.assertEqual(PaymentOrder.objects.get().status, 'Paid')
        self.assertEqual(StudentRecharge.objects.count(), 1)
        txn = FinancialTransaction.objects.get()
        self.assertEqual(txn.payment_method, 'Razorpay / UPI')
        self.assertEqual(txn.gateway_reference, 'pay_TEST999')

        # Duplicate verify must be idempotent
        dup_verify = self._post_json('/api/payments/verify/', {
            'razorpay_order_id': 'order_TEST123456',
            'razorpay_payment_id': 'pay_TEST999',
            'razorpay_signature': sig,
        }, **self._android_headers())
        self.assertEqual(dup_verify.status_code, 200)
        self.assertTrue(dup_verify.json()['already_processed'])
        self.assertEqual(StudentRecharge.objects.count(), 1)

        # Follow-up Razorpay webhook must also be idempotent
        wh_body = json.dumps({
            'event': 'payment.captured',
            'payload': {'payment': {'entity': {'id': 'pay_TEST999', 'order_id': 'order_TEST123456'}}},
        }).encode('utf-8')
        wh_res = self.client.post(
            '/api/payments/razorpay/webhook/', wh_body, content_type='application/json',
            HTTP_X_RAZORPAY_SIGNATURE=_webhook_sig(wh_body),
        )
        self.assertEqual(wh_res.status_code, 200)
        self.assertTrue(wh_res.json()['already_processed'])
        self.assertEqual(StudentRecharge.objects.count(), 1)

    @patch('Source2Destination.payment_gateway.urllib.request.urlopen')
    def test_franchise_validity_order_settled_via_webhook_and_failed_event(self, mock_urlopen):
        mock_urlopen.return_value.__enter__.return_value.read.return_value = json.dumps({
            'id': 'order_VAL30', 'amount': 19900, 'currency': 'INR',
        }).encode('utf-8')

        self.client.force_login(self.partner_user)
        create_res = self._post_json('/api/payments/create-order/', {
            'student_code': self.student.code, 'plan_code': self.val_plan.code,
        })
        self.assertEqual(create_res.status_code, 200)

        # Webhook settles validity plan even if client never called /verify/
        wh_body = json.dumps({
            'event': 'payment.captured',
            'payload': {'payment': {'entity': {'id': 'pay_VAL30', 'order_id': 'order_VAL30'}}},
        }).encode('utf-8')
        bad_wh = self.client.post(
            '/api/payments/razorpay/webhook/', wh_body, content_type='application/json',
            HTTP_X_RAZORPAY_SIGNATURE='wrong',
        )
        self.assertEqual(bad_wh.status_code, 401)
        ok_wh = self.client.post(
            '/api/payments/razorpay/webhook/', wh_body, content_type='application/json',
            HTTP_X_RAZORPAY_SIGNATURE=_webhook_sig(wh_body),
        )
        self.assertEqual(ok_wh.status_code, 200)
        self.assertFalse(ok_wh.json()['already_processed'])
        self.student.refresh_from_db()
        self.assertEqual(self.student.billing_plan_type, 'validity')
        self.assertIsNotNone(self.student.validity_expiry)

        # Failed payment webhook marks a new order as Failed without crediting
        mock_urlopen.return_value.__enter__.return_value.read.return_value = json.dumps({
            'id': 'order_FAIL1', 'amount': 5000, 'currency': 'INR',
        }).encode('utf-8')
        fail_order_res = self._post_json('/api/payments/create-order/', {
            'student_code': self.student.code, 'plan_type': 'pay_per_minute', 'amount': '50.00',
        })
        self.assertEqual(fail_order_res.status_code, 200)
        fail_body = json.dumps({
            'event': 'payment.failed',
            'payload': {'payment': {'entity': {'id': 'pay_FAIL1', 'order_id': 'order_FAIL1', 'error_description': 'UPI declined'}}},
        }).encode('utf-8')
        fail_res = self.client.post(
            '/api/payments/razorpay/webhook/', fail_body, content_type='application/json',
            HTTP_X_RAZORPAY_SIGNATURE=_webhook_sig(fail_body),
        )
        self.assertEqual(fail_res.status_code, 200)
        failed_order = PaymentOrder.objects.get(gateway_order_id='order_FAIL1')
        self.assertEqual(failed_order.status, 'Failed')
        self.assertEqual(failed_order.failure_reason, 'UPI declined')
