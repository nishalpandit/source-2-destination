import hashlib
import hmac
import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings

from .calling_services import CallingDurationEngine, RechargeService
from .device_access import token_digest
from .models import CallRecord, FinancialTransaction, KioskDevice, RechargePlan, School, SchoolAdminProfile, Student, StudentRecharge


@override_settings(CALL_GATEWAY_SECRET='test-calls', PAYMENT_WEBHOOK_SECRET='test-payments')
class CallingPlanTests(TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 7, 12, 30, tzinfo=timezone.utc)
        clock = patch('django.utils.timezone.now', side_effect=lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)
        self.school = School.objects.create(code='PLANS', name='Test Campus', timezone='Asia/Kolkata',
                                            daily_duration_cap=10)
        self.student = Student.objects.create(
            code='TEST-STUDENT', calling_code='TEST-CALL', school=self.school, name='Student',
            primary_phone='9812345678', pin='9245',
        )
        self.device_token = 'kiosk-credential-for-test-fixture-only'
        self.device = KioskDevice.objects.create(
            device_id='TEST-KIOSK', school=self.school, name='Kiosk', assigned_student=self.student,
            api_token_digest=token_digest(self.device_token),
        )

    def post(self, url, data, **headers):
        return self.client.post(url, json.dumps(data), content_type='application/json', **headers)

    def event(self, url, data, key='test-calls'):
        body = json.dumps(data)
        timestamp = str(int(self.now.timestamp()))
        signature = hmac.new(key.encode(), f'{timestamp}.{url}.{body}'.encode(), hashlib.sha256).hexdigest()
        return self.post(url, data, HTTP_X_S2D_TIMESTAMP=timestamp, HTTP_X_S2D_SIGNATURE=signature)

    def login(self, pin='9245'):
        return self.post('/api/student/auth/', {
            'device_id': self.device.device_id, 'student_code': self.student.calling_code, 'pin': pin,
        }, HTTP_X_DEVICE_TOKEN=self.device_token)

    def authorize(self, token):
        return self.post('/api/call/authorize/', {
            'student_code': self.student.code, 'device_id': self.device.device_id,
            'dialed_number': self.student.primary_phone,
        }, HTTP_AUTHORIZATION=f'Bearer {token}', HTTP_X_DEVICE_TOKEN=self.device_token)

    def start(self, expected_seconds):
        token = self.login().json()['session_token']
        response = self.authorize(token)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()['max_seconds'], expected_seconds)
        data = {'call_id': response.json()['call_id'], 'gateway_reference': response.json()['call_id']}
        self.assertEqual(self.event('/api/call/prepare/', data).status_code, 200)
        return token, data

    def finish(self, data, duration):
        self.assertEqual(self.event('/api/call/connect/', data).status_code, 200)
        self.now += timedelta(seconds=duration)
        return self.event('/api/call/terminate/', {**data, 'duration_seconds': duration})

    def test_daily_validity_cutoff_remaining_time_and_session_replay(self):
        self.assertEqual(self.login().status_code, 403)
        RechargeService.process_recharge(self.student, validity_days=7)
        self.assertEqual(self.login(pin='').status_code, 401)
        token, data = self.start(300)
        self.assertEqual(self.authorize(token).status_code, 403)
        self.assertEqual(self.login().status_code, 409)
        self.assertEqual(self.post('/api/call/terminate/', {**data, 'duration_seconds': 1}).status_code, 401)
        self.assertFalse(self.finish(data, 300).json()['require_reauth'])
        _, data = self.start(300)
        self.assertEqual(self.finish(data, 273).status_code, 200)
        _, data = self.start(27)
        self.assertEqual(self.finish(data, 28).json()['duration_seconds'], 27)
        self.assertEqual(self.login().json()['error'], 'DAILY_LIMIT_REACHED')

    def test_weekly_quota_counts_connections_and_resets_on_monday(self):
        self.school.calling_frequency_type = 'weekly'
        self.school.weekly_call_limit = 2
        self.school.weekly_max_call_duration = 3
        self.school.save()
        RechargeService.process_recharge(self.student, validity_days=21)
        _, data = self.start(180)
        self.assertEqual(self.event('/api/call/terminate/', {
            **data, 'duration_seconds': 0, 'termination_reason': 'No Answer',
        }).status_code, 200)
        for _ in range(2):
            _, data = self.start(180)
            self.assertEqual(self.finish(data, 15).status_code, 200)
        self.assertEqual(self.login().json()['error'], 'WEEKLY_LIMIT_REACHED')
        self.now += timedelta(days=7)
        self.start(180)

    def test_prepaid_webhook_and_call_settlement_are_idempotent(self):
        self.school.billing_plan_type = 'pay_per_minute'
        self.school.calling_frequency_type = 'weekly'
        self.school.save()
        plan = RechargePlan.objects.create(
            code='TEST-PLAN', name='Prepaid', school=self.school, plan_type='pay_per_minute', price=100,
        )
        payment = {'student_code': self.student.code, 'plan_code': plan.code, 'status': 'successful',
                   'transaction_id': 'verified-payment', 'amount': '100.00'}
        for _ in range(2):
            response = self.event('/api/payments/webhook/', payment, key='test-payments')
            self.assertEqual(response.status_code, 200, response.content)
            self.assertEqual(response.json()['seconds_added'], 6000)
        self.assertEqual(StudentRecharge.objects.count(), 1)
        transaction = FinancialTransaction.objects.get()
        self.assertEqual(transaction.recharge, StudentRecharge.objects.get())
        self.assertEqual(transaction.gateway_reference, 'verified-payment')
        self.assertEqual(transaction.amount, Decimal('100.00'))
        token, data = self.start(600)
        self.assertEqual(self.finish(data, 30).json()['amount_deducted'], 0.50)
        self.assertEqual(self.event('/api/call/terminate/', {
            **data, 'duration_seconds': 30,
        }).json()['remaining_seconds'], 5970)
        self.assertEqual(CallRecord.objects.count(), 1)
        self.assertNotEqual(self.authorize(token).status_code, 401)
        self.student.refresh_from_db()
        self.assertEqual(self.student.wallet_balance, Decimal('99.50'))

    def test_daily_prepaid_stops_at_the_remaining_balance(self):
        self.school.billing_plan_type = 'pay_per_minute'
        self.school.save()
        RechargeService.process_recharge(self.student, amount='0.50')
        _, data = self.start(30)
        self.assertEqual(self.finish(data, 33).json()['remaining_seconds'], 0)
        self.assertEqual(self.login().json()['error'], 'BALANCE_EXHAUSTED')

    def test_controller_reconciles_at_the_school_schedule_deadline(self):
        self.now = self.now.replace(hour=15, minute=29, second=40)
        RechargeService.process_recharge(self.student, validity_days=1)
        _, data = self.start(20)
        result = self.event('/api/call/connect/', data).json()
        self.assertEqual(result['max_seconds'], 20)
        self.now += timedelta(seconds=25)
        overdue = self.event('/api/call/reconcile/', {}).json()['overdue']
        self.assertEqual(overdue[0]['call_id'], data['call_id'])
        self.assertEqual(self.event('/api/call/terminate/', {**data, 'duration_seconds': 25}).json()['duration_seconds'], 20)
        self.now += timedelta(days=1)
        self.assertEqual(self.login().json()['error'], 'VALIDITY_EXPIRED')

    def test_school_policy_form_and_unavailable_catalog_plan(self):
        user = get_user_model().objects.create_user('policy-school-admin')
        SchoolAdminProfile.objects.create(user=user, school=self.school, admin_id='PLANS-ADMIN')
        self.client.force_login(user)
        policy = {
            'action': 'save_school_policy', 'calling_frequency_type': 'daily', 'daily_duration_cap': 15,
            'weekly_call_limit': 1, 'weekly_max_call_duration': 10, 'billing_plan_type': 'validity',
            'default_validity_days': 60, 'rate_per_minute': '1.00',
        }
        response = self.client.post('/school-admin/calling-duration/', {**policy, 'daily_duration_cap': 12})
        self.assertContains(response, 'Select a valid choice')
        self.assertEqual(self.client.post('/school-admin/calling-duration/', policy).status_code, 302)
        self.school.refresh_from_db()
        self.assertEqual(self.school.daily_duration_cap, 15)
        self.assertEqual(self.school.default_validity_days, 60)

        other = School.objects.create(code='OTHER-PLANS', name='Other Campus')
        plan = RechargePlan.objects.create(code='FOREIGN-PLAN', name='Foreign', school=other, price=100)
        response = self.client.post('/school-admin/recharges/student-recharge.html', {
            'student_id': self.student.code, 'plan_id': plan.code,
        })
        self.assertContains(response, 'Select an eligible student and recharge plan.')
        self.assertFalse(StudentRecharge.objects.exists())
        self.assertEqual(CallingDurationEngine.resolve_limits(self.student)['auto_cutoff_minutes'], 5)

    def test_super_admin_can_create_a_pay_per_minute_plan(self):
        self.client.force_login(get_user_model().objects.create_superuser('hq-test'))
        policy_page = self.client.get('/super-admin/calling-duration/')
        self.assertEqual(policy_page.status_code, 200)
        self.assertEqual(policy_page.context['policy_school'], self.school)
        self.school.billing_plan_type = 'pay_per_minute'
        self.school.save()
        response = self.client.post('/super-admin/recharges/create-plan.html', {
            'name': 'Usage credit', 'plan_type': 'pay_per_minute', 'school': self.school.pk,
            'price': '100.00', 'status': 'Active',
        })
        self.assertEqual(response.status_code, 302, response.context and response.context['form'].errors)
        self.assertEqual(RechargePlan.objects.get().price, Decimal('100.00'))
