from datetime import date, timedelta
from decimal import Decimal
from io import BytesIO
import uuid

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase, override_settings
from django.utils import timezone
from openpyxl import Workbook

from .models import (
    AcademicClass, CallRecord, ClassSection, FinancialTransaction, Franchise,
    FranchiseRechargeRequest, Guardian, HostelWarden, KioskDevice, RechargePlan, School, SchoolAdminProfile,
    Student, StudentRecharge, SystemAuditLog, ValidityExtensionLog,
)


class ReleaseAccessTests(TestCase):
    def setUp(self):
        users = get_user_model()
        self.hq = users.objects.create_superuser('release-hq')
        self.partner = users.objects.create_user('release-partner')
        self.school_admin = users.objects.create_user('release-school')
        self.franchise = Franchise.objects.create(code='F1', name='Franchise', user=self.partner)
        foreign = Franchise.objects.create(code='F2', name='Foreign franchise')
        self.school = School.objects.create(code='S1', name='School', franchise=self.franchise, billing_plan_type='pay_per_minute')
        self.other = School.objects.create(code='S2', name='Other school', franchise=foreign)
        self.profile = SchoolAdminProfile.objects.create(
            user=self.school_admin, school=self.school, admin_id='ADM-RELEASE', name='School admin',
        )
        self.student = self.make_student(self.school, 'ST1')
        self.foreign = self.make_student(self.other, 'ST2')

    def make_student(self, school, code):
        return Student.objects.create(
            school=school, code=code, calling_code=f'CALL-{code}', name=f'Student {code}',
            gender='Male', primary_phone='9812345678', pin='6432', wallet_balance=50,
            validity_expiry=timezone.localdate() + timedelta(days=3),
        )

    def test_school_and_franchise_cannot_view_or_edit_foreign_records(self):
        guardian = Guardian.objects.create(school=self.other, student=self.foreign, code='G2', name='Foreign guardian')
        warden = HostelWarden.objects.create(school=self.other, code='W2', name='Foreign warden')
        self.client.force_login(self.school_admin)
        for path in (
            'students/details.html?id=ST2', 'students/edit.html?id=ST2',
            'students/export.csv?id=ST2', f'guardians/details.html?id={guardian.code}',
            f'guardians/edit.html?id={guardian.code}', f'hostel-wardens/details.html?id={warden.code}',
            f'hostel-wardens/edit.html?id={warden.code}',
        ):
            with self.subTest(path=path):
                self.assertEqual(self.client.get(f'/school-admin/{path}').status_code, 404)
        expiry = self.foreign.validity_expiry
        response = self.client.post('/school-admin/validity/extend-student/', {
            'student_id': self.foreign.code, 'days': 7,
        }, content_type='application/json')
        self.assertEqual(response.status_code, 404)
        self.foreign.refresh_from_db()
        self.assertEqual(self.foreign.validity_expiry, expiry)

        self.client.force_login(self.partner)
        for kind, code in (('schools', self.other.code), ('students', self.foreign.code)):
            for action in ('details', 'edit'):
                self.assertEqual(self.client.get(f'/franchise/{kind}/{action}.html?id={code}').status_code, 404)
            self.assertEqual(self.client.post(f'/franchise/{kind}/edit.html?id={code}', {'name':'Changed'}).status_code, 404)
        self.assertContains(self.client.get(f'/franchise/students/details.html?id={self.student.code}'), self.student.name)

    def test_franchise_onboarding_cannot_reuse_an_existing_login(self):
        self.client.force_login(self.partner)
        previous = self.hq.password
        response = self.client.post('/franchise/schools/add.html', {
            'name': 'Test new school', 'city': 'City', 'username': self.hq.username, 'password': 'example',
        })
        self.assertEqual(response.status_code, 400)
        self.hq.refresh_from_db()
        self.assertEqual(self.hq.password, previous)
        self.assertFalse(School.objects.filter(name='Test new school').exists())

    def test_call_data_is_authenticated_and_scoped(self):
        CallRecord.objects.create(
            school=self.school, student=self.student, call_id='TEST-CALL-DATA', destination_number=self.student.primary_phone,
        )
        own = f'/api/school/{self.school.code}/call-data/'
        other = f'/api/school/{self.other.code}/call-data/'
        self.assertEqual(self.client.get(own).status_code, 401)
        for user in (self.school_admin, self.partner):
            self.client.force_login(user)
            self.assertEqual(self.client.get(own).json()['total_calls'], 1)
            self.assertEqual(self.client.get(other).status_code, 404)

    def test_deactivation_uses_profile_code_and_revokes_portal_access(self):
        school_client = Client()
        school_client.force_login(self.school_admin)
        self.assertEqual(school_client.get('/school-admin/dashboard.html').status_code, 200)
        self.client.force_login(self.hq)
        response = self.client.post('/super-admin/school-admins/status/', {
            'id': self.profile.admin_id, 'status': 'Deactivated',
        }, content_type='application/json')
        self.assertEqual(response.json()['count'], 1)
        self.profile.refresh_from_db()
        self.school_admin.refresh_from_db()
        self.assertEqual(self.profile.status, 'Deactivated')
        self.assertFalse(self.school_admin.is_active)
        self.assertEqual(school_client.get('/school-admin/dashboard.html').status_code, 302)

    def test_policy_save_redirects_to_selected_school_for_both_roles(self):
        policy = {
            'action':'save_school_policy', 'school':self.school.pk,
            'calling_frequency_type':'daily', 'daily_duration_cap':10, 'weekly_call_limit':1,
            'weekly_max_call_duration':10, 'billing_plan_type':'pay_per_minute',
            'default_validity_days':30, 'rate_per_minute':'1.00',
        }
        for role, user in (('super-admin', self.hq), ('franchise', self.partner)):
            self.client.force_login(user)
            path = f'/{role}/calling-duration/'
            response = self.client.post(path, policy, follow=True)
            self.assertEqual(response.redirect_chain, [(f'{path}?school={self.school.pk}', 302)])
            self.assertContains(response, 'School calling policy saved.')
            self.school.refresh_from_db()
            self.assertEqual(self.school.daily_duration_cap, 10)

    def test_bulk_extension_requires_one_school_and_preserves_suspension(self):
        self.student.code_status = 'Suspended'
        self.student.save(update_fields=['code_status'])
        own_expiry, foreign_expiry = self.student.validity_expiry, self.foreign.validity_expiry
        self.client.force_login(self.hq)
        route = '/super-admin/validity/overview.html'
        for payload, status in (
            ({'days': '10'}, 404),
            ({'school': 'UNKNOWN', 'days': '10'}, 404),
            ({'school': self.school.code, 'days': 'bad'}, 400),
        ):
            with self.subTest(payload=payload):
                self.assertEqual(self.client.post(route, payload).status_code, status)
        self.student.refresh_from_db()
        self.assertEqual(self.student.validity_expiry, own_expiry)
        self.assertFalse(ValidityExtensionLog.objects.exists())

        self.assertEqual(self.client.post(route, {'school': self.school.code, 'days': '10'}).status_code, 302)
        self.student.refresh_from_db()
        self.foreign.refresh_from_db()
        self.assertEqual(self.student.validity_expiry, own_expiry + timedelta(days=10))
        self.assertEqual(self.student.code_status, 'Suspended')
        self.assertEqual(self.foreign.validity_expiry, foreign_expiry)
        self.assertEqual(ValidityExtensionLog.objects.get().school, self.school)

    def test_school_quick_extend_saves_the_selected_date(self):
        self.client.force_login(self.school_admin)
        expiry = self.student.validity_expiry + timedelta(days=15)
        route = '/school-admin/validity/index.html'
        data = {'action': 'extend_validity', 'student_id': self.student.code, 'validity_expiry': expiry.isoformat()}
        self.assertEqual(self.client.post(route, {**data, 'validity_expiry': '2026-02-31'}).status_code, 400)
        self.assertFalse(ValidityExtensionLog.objects.exists())
        self.assertEqual(self.client.post(route, data).status_code, 302)
        self.student.refresh_from_db()
        self.assertEqual(self.student.validity_expiry, expiry)
        self.assertEqual(ValidityExtensionLog.objects.get().days_extended, 15)

    def test_franchise_creation_rejects_bad_commission_before_creating_a_user(self):
        self.client.force_login(self.hq)
        route = '/super-admin/franchises/add.html'
        data = {'code': 'F3', 'name': 'New franchise', 'username': 'pending-franchise', 'commission_rate': 'abc'}
        self.assertEqual(self.client.post(route, data).status_code, 400)
        self.assertFalse(get_user_model().objects.filter(username=data['username']).exists())
        self.assertFalse(Franchise.objects.filter(code=data['code']).exists())
        self.assertEqual(self.client.post(route, {
            **data, 'commission_rate': '12.50', 'password': 'Compass!River-Ledge37',
        }).status_code, 302)
        self.assertEqual(Franchise.objects.get(code=data['code']).user.username, data['username'])

    def test_receipts_and_franchise_sections_use_the_requested_scoped_record(self):
        self.client.force_login(self.hq)
        txn = FinancialTransaction.objects.create(transaction_id='TX-OWN', school=self.school, amount=0)
        self.assertContains(self.client.get(f'/super-admin/payments/details.html?id={txn.transaction_id}'), '₹0.00')
        self.assertEqual(self.client.get('/super-admin/payments/details.html?id=MISSING').status_code, 404)

        recharges = '/franchise/transactions/details.html'
        sections = '/franchise/classes/sections.html'
        own_class = AcademicClass.objects.create(school=self.school, code='CLS-1', name='Grade One')
        ClassSection.objects.create(school=self.school, academic_class=own_class, code='SEC-1', name='Fixture Section')
        foreign_class = AcademicClass.objects.create(school=self.other, code=own_class.code, name=own_class.name)
        for student in (self.student, self.foreign):
            StudentRecharge.objects.create(
                recharge_id=student.code, student=student, school=student.school, plan_name_cache='Calling balance',
                status='Pending', amount=25,
            )
        self.client.force_login(self.partner)
        self.assertContains(self.client.get(recharges, {'id': self.student.code}), 'Pending')
        self.assertContains(self.client.get(sections, {'class': own_class.pk}), 'Fixture Section')
        self.assertEqual(self.client.get(recharges, {'id': self.foreign.code}).status_code, 404)
        self.assertEqual(self.client.get(sections, {'class': foreign_class.pk}).status_code, 404)
        self.assertEqual(self.client.get('/franchise/dashboard.html').status_code, 200)

    def test_student_sync_reports_invalid_rows_without_blocking_other_students(self):
        self.client.force_login(self.school_admin)
        response = self.client.post(f'/api/school/{self.school.code}/students/sync/', {
            'students': [
                1,
                {'code': 'INVALID', 'name': 'Invalid student', 'remaining_minutes': -1},
                {'code': 'VALID', 'name': 'Valid student', 'remaining_minutes': 0},
            ],
        }, content_type='application/json')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['created'], 1)
        self.assertEqual(len(response.json()['errors']), 2)
        self.assertFalse(Student.objects.filter(code='INVALID').exists())
        self.assertEqual(Student.objects.get(code='VALID').remaining_minutes, 0)

    def test_device_registration_validates_active_school_and_audits_the_saved_device(self):
        self.client.force_login(self.hq)
        self.other.status = 'Suspended'
        self.other.save(update_fields=['status'])
        route = '/super-admin/devices/register.html'
        show = self.client.get(route)
        self.assertContains(show, 'data-server-submit')
        self.assertNotContains(show, f'value="{self.other.code}"')
        payload = {
            'deviceName': 'Library Terminal', 'school': self.other.code,
            'policy': 'warden', 'allowed_gender': 'Male', 'wingLocation': 'Library Wing',
        }
        self.assertContains(self.client.post(route, payload), 'Select a valid choice', status_code=400)
        self.assertFalse(KioskDevice.objects.exists())
        self.assertFalse(SystemAuditLog.objects.exists())
        result = self.client.post(route, {**payload, 'school': self.school.code})
        self.assertEqual(result.status_code, 302)
        device = KioskDevice.objects.get()
        self.assertEqual(device.hardware_model, '')
        self.assertEqual(device.policy_profile, payload['policy'])
        self.assertEqual(device.allowed_gender, 'Male')
        detail = self.client.get(result.url)
        self.assertContains(detail, 'Library Terminal')
        self.assertContains(detail, 'Not reported yet')
        self.assertContains(detail, 'value="delete"')
        self.assertTrue(SystemAuditLog.objects.filter(
            actor=self.hq.username, target_domain='KioskDevice', target_id=device.device_id, action_type='CREATE',
        ).exists())

        # Unenrolled devices do not count as online/compliant and expose Male/Female gender labels cleanly.
        KioskDevice.objects.filter(pk=device.pk).update(status='Online', kiosk_mode_locked=True)
        list_res = self.client.get('/super-admin/devices/list.html')
        self.assertEqual(list_res.context['online_count'], 0)
        self.assertEqual(list_res.context['compliant_count'], 0)
        self.assertIn('"genderLabel": "Male Only"', list_res.content.decode('utf-8'))

        # Changing gender on edit clears incompatible assigned students and active sessions.
        female = self.make_student(self.school, 'ST-DEL-F')
        female.gender = 'Female'
        female.active_session_token = 'SESS-TEMP'
        female.session_device_id = device.device_id
        female.save(update_fields=['gender', 'active_session_token', 'session_device_id'])
        device.allowed_gender = 'All'
        device.assigned_student = female
        device.save(update_fields=['allowed_gender', 'assigned_student'])
        device.assigned_students.add(self.student, female)
        edit_res = self.client.post(f'{route}?id={device.device_id}', {
            'device_id': device.device_id, 'deviceName': 'Library Terminal', 'school': self.school.code,
            'policy': 'warden', 'allowed_gender': 'Male', 'wingLocation': 'Library Wing',
        })
        self.assertEqual(edit_res.status_code, 302)
        device.refresh_from_db()
        female.refresh_from_db()
        self.assertCountEqual(list(device.assigned_students.values_list('pk', flat=True)), [self.student.pk])
        self.assertIsNone(device.assigned_student)
        self.assertIsNone(female.active_session_token)

        # Delete works from both /super-admin/devices/action/ (form) and /super-admin/devices/delete/ (JSON).
        self.assertEqual(self.client.post('/super-admin/devices/delete/', {'ids': ['UNKNOWN']}, content_type='application/json').status_code, 404)
        self.assertEqual(self.client.post('/super-admin/devices/action/', {'device_id': device.device_id, 'action': 'delete'}).status_code, 302)
        self.assertFalse(KioskDevice.objects.filter(pk=device.pk).exists())
        self.assertTrue(SystemAuditLog.objects.filter(target_domain='KioskDevice', target_id=device.device_id, action_type='DELETE').exists())

        extra = KioskDevice.objects.create(device_id='DEV-DEL-2', school=self.school, name='Extra Booth')
        del_json = self.client.post('/super-admin/devices/delete/', {'ids': [extra.device_id]}, content_type='application/json')
        self.assertEqual(del_json.status_code, 200)
        self.assertEqual(del_json.json()['deleted'], 1)
        self.assertFalse(KioskDevice.objects.filter(device_id='DEV-DEL-2').exists())

    def test_manual_validity_is_audited_and_only_settled_payments_count_as_revenue(self):
        from .calling_services import RechargeService

        self.school.billing_plan_type = 'validity'
        self.school.save(update_fields=['billing_plan_type'])
        self.client.force_login(self.hq)
        page = '/super-admin/recharges/overview.html'
        allocation = {'action': 'allocate', 'plan_type': 'validity', 'validity_days': '7',
                      'target_code': self.student.code, 'amount': '100'}
        self.assertEqual(self.client.post(page, allocation).status_code, 302)
        recharge = StudentRecharge.objects.get()
        self.assertEqual(recharge.validity_days_added, 7)
        self.assertEqual(recharge.amount, 0)
        self.assertFalse(FinancialTransaction.objects.exists())
        self.assertEqual(self.client.get('/super-admin/dashboard.html').context['total_revenue'], '0.00')
        self.assertTrue(SystemAuditLog.objects.filter(target_id=recharge.recharge_id).exists())

        plan = RechargePlan.objects.create(
            code='PAY-VALIDITY', name='Validity', price='42.75', plan_type='validity',
            validity_days=7, school=self.school, status='Active',
        )
        plan.refresh_from_db()
        for _ in range(2):
            RechargeService.process_recharge(self.student, plan=plan, amount='42.75', payment_reference='verified')
        self.assertEqual(FinancialTransaction.objects.count(), 1)
        self.assertEqual(self.client.get('/super-admin/dashboard.html').context['total_revenue'], '42.75')
        self.assertContains(self.client.get('/super-admin/payments/overview.html'), '₹42.75')

    def test_bulk_student_recharge_filters_mixed_types_and_prevents_duplicates(self):
        self.school.billing_plan_type = 'pay_per_minute'
        self.school.save(update_fields=['billing_plan_type'])
        self.other.billing_plan_type = 'validity'
        self.other.save(update_fields=['billing_plan_type'])

        second = Student.objects.create(
            code='ST-BULK-2', calling_code='9102', school=self.school, name='Second Student', status='Active',
        )
        suspended = Student.objects.create(
            code='ST-BULK-3', calling_code='9103', school=self.school, name='Suspended Student', status='Suspended',
        )

        self.client.force_login(self.hq)
        page = '/super-admin/recharges/overview.html'

        # Filter by school
        filtered = self.client.get(f'{page}?school={self.school.code}&q=Second')
        self.assertEqual(filtered.status_code, 200)
        self.assertContains(filtered, 'Second Student')
        self.assertNotContains(filtered, 'Foreign student')

        # Empty selection rejected gracefully
        empty_resp = self.client.post(page, {'action': 'bulk_allocate', 'plan_type': 'pay_per_minute', 'amount': '50'}, follow=True)
        self.assertContains(empty_resp, 'Select at least one student to recharge.')

        # Mixed selection: 2 eligible PPM + 1 suspended + 1 previously-validity student (switches cleanly!)
        initial_wallet = self.student.wallet_balance
        foreign_wallet = self.foreign.wallet_balance
        payload = {
            'action': 'bulk_allocate',
            'plan_type': 'pay_per_minute',
            'amount': '100',
            'batch_token': 'batch-test-ppm-1',
            'note': 'Monthly credit',
            'student_ids': [self.student.code, second.code, suspended.code, self.foreign.code],
        }
        resp = self.client.post(page, payload, follow=True)
        self.assertContains(resp, 'Recharged 3 students (₹300.00 total).')
        self.assertContains(resp, 'Skipped 1')
        self.student.refresh_from_db()
        second.refresh_from_db()
        suspended.refresh_from_db()
        self.foreign.refresh_from_db()
        self.assertEqual(self.student.wallet_balance, initial_wallet + Decimal('100.00'))
        self.assertEqual(second.wallet_balance, Decimal('100.00'))
        self.assertEqual(suspended.wallet_balance, Decimal('0.00'))
        self.assertEqual(self.foreign.wallet_balance, foreign_wallet + Decimal('100.00'))
        self.assertEqual(self.foreign.billing_plan_type, 'pay_per_minute')
        self.assertTrue(SystemAuditLog.objects.filter(target_id='batch-test-ppm-1').exists())

        # Duplicate batch_token must not double-credit
        dup_resp = self.client.post(page, payload, follow=True)
        self.assertContains(dup_resp, 'already processed')
        self.student.refresh_from_db()
        self.assertEqual(self.student.wallet_balance, initial_wallet + Decimal('100.00'))

        # Bulk validity extension switches student back to validity without mismatch error
        old_expiry = self.foreign.validity_expiry
        val_resp = self.client.post(page, {
            'action': 'bulk_allocate',
            'plan_type': 'validity',
            'validity_days': '15',
            'batch_token': 'batch-test-val-1',
            'student_ids': [self.foreign.code],
        }, follow=True)
        self.assertContains(val_resp, 'Recharged 1 student.')
        self.foreign.refresh_from_db()
        self.assertEqual(self.foreign.billing_plan_type, 'validity')
        self.assertGreater(self.foreign.validity_expiry, old_expiry)

    def test_school_and_franchise_onboarding_require_explicit_strong_passwords(self):
        self.client.force_login(self.hq)
        school_path = '/super-admin/schools/add.html'
        school = {'name': 'Fresh School', 'code': 'FRESH', 'city': 'Delhi', 'username': 'fresh-school'}
        franchise_path = '/super-admin/franchises/add.html'
        franchise = {'name': 'Fresh Franchise', 'code': 'FRESH-FR', 'username': 'fresh-franchise'}
        for path, data in ((school_path, school), (franchise_path, franchise)):
            page = self.client.get(path)
            self.assertContains(page, 'type="password"')
            self.assertNotContains(page, 'value="12345"')
            self.assertEqual(self.client.post(path, data).status_code, 400)
            self.assertEqual(self.client.post(path, {**data, 'password': '12345'}).status_code, 400)
            self.assertFalse(get_user_model().objects.filter(username=data['username']).exists())
            self.assertEqual(self.client.post(path, {**data, 'password': 'BluePebble!7Marine'}).status_code, 302)
            user = get_user_model().objects.get(username=data['username'])
            self.assertTrue(user.check_password('BluePebble!7Marine'))
        self.assertCountEqual(SystemAuditLog.objects.values_list('target_domain', flat=True), ['School', 'Franchise'])

    def test_headquarters_roles_enforce_module_permissions_and_revocation(self):
        staff = get_user_model().objects.create_user('finance-staff', is_staff=True)
        self.client.force_login(self.hq)
        route = '/super-admin/settings/roles.html'
        self.assertContains(self.client.get(route), 'Role &amp; Permission Management')
        result = self.client.post(route, {'action': 'save', 'name': 'Finance', 'members': [staff.pk],
                                          'permissions': ['view_rechargeplan']})
        self.assertEqual(result.status_code, 302)
        group = Group.objects.get(name='HQ: Finance')
        self.assertTrue(staff.groups.filter(pk=group.pk).exists())
        delegated = Client()
        delegated.force_login(staff)
        self.assertContains(delegated.get('/super-admin/dashboard.html'), 'Assigned Modules')
        self.assertEqual(delegated.get('/super-admin/recharges/overview.html').status_code, 200)
        self.assertEqual(delegated.post('/super-admin/recharges/create-plan.html').status_code, 403)
        self.assertEqual(delegated.get('/super-admin/devices/list.html').status_code, 403)
        self.assertEqual(delegated.get(route).status_code, 403)
        self.assertEqual(delegated.get('/admin/').status_code, 403)
        self.assertEqual(delegated.get(f'/api/school/{self.school.code}/call-data/').status_code, 403)
        update = {'action': 'save', 'name': 'Finance', 'members': [staff.pk], 'permissions': ['change_rechargeplan']}
        self.assertEqual(self.client.post(f'{route}?id={group.pk}', update).status_code, 302)
        self.assertEqual(delegated.get('/super-admin/recharges/create-plan.html').status_code, 200)
        self.assertEqual(self.client.post(f'{route}?id={group.pk}', {'action': 'delete'}).status_code, 302)
        self.assertEqual(delegated.get('/super-admin/recharges/overview.html').status_code, 403)
        self.assertEqual(SystemAuditLog.objects.filter(target_domain='Headquarters Roles').count(), 3)

    def test_franchise_student_report_screen_and_export_share_filtered_totals(self):
        when = timezone.now() - timedelta(days=3)
        for student, call_id, duration in ((self.student, 'OWN-SUM', 91), (self.foreign, 'OTHER-SUM', 180)):
            CallRecord.objects.create(
                school=student.school, student=student, call_id=call_id, destination_number=student.primary_phone,
                start_time=when, duration_seconds=duration,
            )
        self.client.force_login(self.partner)
        query = {'school': self.school.pk, 'from_date': timezone.localdate(when).isoformat()}
        page = self.client.get('/franchise/reports/students.html', query)
        self.assertContains(page, self.student.name)
        self.assertNotContains(page, self.foreign.name)
        self.assertEqual(list(page.context['report_page'])[0].connected_seconds, 91)
        export = self.client.get('/franchise/reports/students.csv', query)
        self.assertContains(export, ',1,91')
        self.assertNotContains(export, self.foreign.name)
        self.assertEqual(self.client.get('/franchise/reports/students.csv', {'school': self.other.pk}).status_code, 400)

    def test_notification_template_persists_without_fabricated_dispatch_history(self):
        self.client.force_login(self.hq)
        route = '/super-admin/settings/notifications.html'
        response = self.client.post(route, {
            'subject': 'Campus calling expiry', 'body': 'Contact the school about renewal.',
        }, follow=True)
        self.assertContains(response, 'Campus calling expiry')
        self.assertContains(response, 'Contact the school about renewal.')
        self.assertNotContains(response, 'Recharge Receipt')

    def test_franchise_credit_request_credits_once_after_approval(self):
        plan = RechargePlan.objects.create(
            code='FRANCHISE-CREDIT', name='Talk credit', school=self.school, plan_type='pay_per_minute', price=100,
        )
        path = '/franchise/recharges/'
        self.client.force_login(self.partner)
        request_id = uuid.uuid4()
        submission = {'request_id': str(request_id), 'student_id': self.student.code, 'plan_code': plan.code}
        for _ in range(2):
            self.assertEqual(self.client.post(path, submission).status_code, 302)
        self.assertEqual(FranchiseRechargeRequest.objects.count(), 1)
        self.assertFalse(StudentRecharge.objects.exists())
        self.assertEqual(self.client.post(path, {**submission, 'student_id': self.foreign.code}).status_code, 404)
        self.client.force_login(self.hq)
        review = {'request_id': str(request_id), 'action': 'approve_franchise_credit'}
        for _ in range(2):
            self.assertEqual(self.client.post('/super-admin/recharges/', review).status_code, 302)
        item = FranchiseRechargeRequest.objects.get(request_id=request_id)
        self.assertEqual(item.status, 'Approved')
        self.assertEqual(item.recharge.seconds_added, 6000)
        self.assertEqual(StudentRecharge.objects.count(), 1)
        self.assertFalse(FinancialTransaction.objects.exists())

    def test_excel_import_previews_scope_and_errors_then_confirms_once(self):
        for portal, user in (('school-admin', self.school_admin), ('franchise', self.partner)):
            with self.subTest(portal=portal):
                self.client.force_login(user)
                workbook = Workbook()
                workbook.active.append(['student_full_name', 'father_authorized_phone', 'school_code'])
                name = f'Workbook student {portal}'
                workbook.active.append([name, '9812223333', self.school.code])
                workbook.active.append([name, '9812223333', self.school.code])
                workbook.active.append(['Foreign workbook student', '9812223334', self.other.code])
                file = BytesIO()
                workbook.save(file)
                path = f'/{portal}/bulk-upload/index.html'
                response = self.client.post(path, {
                    'spreadsheet': SimpleUploadedFile('roster.xlsx', file.getvalue()),
                }, follow=True)
                self.assertContains(response, '1 rows are ready')
                self.assertFalse(Student.objects.filter(name=name).exists())
                preview = response.context['import_draft']
                errors = self.client.get(f'{path}?draft={preview.token}&errors=csv')
                self.assertContains(errors, 'Duplicate')
                self.assertContains(errors, 'assigned school')
                for _ in range(2):
                    response = self.client.post(path, {'action':'confirm', 'draft':str(preview.token)}, follow=True)
                    self.assertContains(response, '1 students imported')
                self.assertEqual(Student.objects.filter(name=name, school=self.school).count(), 1)
                created = Student.objects.get(name=name)
                self.assertRegex(created.calling_code, r'^[1-9][0-9]{3}$')
                self.assertFalse(Student.objects.filter(name='Foreign workbook student').exists())

    @override_settings(CALL_GATEWAY_SECRET='local-callback-test')
    def test_enrollment_and_shared_assignment_work_without_allowing_bare_device_id(self):
        kiosk = Client()
        direct = kiosk.post('/api/v1/kiosk/device/enroll/', {
            'device_id': 'DEV-TEST-ENROLL-99',
            'name': 'Google Pixel 8',
            'allowed_gender': 'Male',
            'school_code': self.school.code,
        }, content_type='application/json')
        self.assertEqual(direct.status_code, 200)
        direct_json = direct.json()
        self.assertEqual(direct_json['status'], 'success')
        self.assertEqual(direct_json['device_id'], 'DEV-TEST-ENROLL-99')
        self.assertEqual(direct_json['name'], 'Google Pixel 8')
        self.assertEqual(direct_json['allowed_gender'], 'Male')
        self.assertTrue(direct_json['device_token'])

        # Re-enrolling an active tablet without X-Device-Token or enrollment_token is blocked;
        # heartbeat without X-Device-Token fails 401 and succeeds with X-Device-Token.
        self.assertEqual(kiosk.post('/api/v1/kiosk/device/enroll/', {
            'device_id': 'DEV-TEST-ENROLL-99',
            'school_code': self.school.code,
        }, content_type='application/json').status_code, 401)
        self.assertEqual(kiosk.post('/api/v1/kiosk/device/heartbeat/', {
            'device_id': 'DEV-TEST-ENROLL-99',
        }, content_type='application/json').status_code, 401)
        self.assertEqual(kiosk.post('/api/v1/kiosk/device/heartbeat/', {
            'device_id': 'DEV-TEST-ENROLL-99',
            'battery_level': 90,
        }, content_type='application/json', HTTP_X_DEVICE_TOKEN=direct_json['device_token']).status_code, 200)
        self.assertEqual(kiosk.post('/api/v1/kiosk/device/heartbeat/', {
            'device_token': direct_json['device_token'],
            'battery_level': 84,
            'signal_strength': 'Wi-Fi (-54 dBm)',
            'kiosk_mode_locked': True,
        }, content_type='application/json').status_code, 200)

        female_student = self.make_student(self.school, 'ST-FEM')
        female_student.gender = 'Female'
        female_student.save(update_fields=['gender'])
        self.assertEqual(kiosk.post('/api/student/auth/', {
            'device_id': 'DEV-TEST-ENROLL-99',
            'student_code': female_student.code,
            'pin': female_student.pin,
        }, content_type='application/json', HTTP_X_DEVICE_TOKEN=direct_json['device_token']).status_code, 403)
        self.assertEqual(kiosk.post('/api/v1/kiosk/device/enroll/', {
            'device_id': 'DEV-TEST-ENROLL-99',
            'school_code': self.other.code,
        }, content_type='application/json').status_code, 403)

        device = KioskDevice.objects.create(device_id='STAGED', school=self.school, name='Staged kiosk', assignment_type='Student')
        second = self.make_student(self.school, 'ST3')
        second.calling_code = '4321'
        second.save(update_fields=['calling_code'])
        device.assigned_students.add(self.student, second)
        payload = {'device_id': device.device_id, 'school_code': self.school.code}
        self.client.force_login(self.hq)
        device_action = '/super-admin/devices/action/'
        issue = self.client.post(device_action, {'device_id':device.device_id, 'action':'issue_enrollment'})
        self.assertEqual(issue.headers['Cache-Control'], 'no-store')
        self.assertEqual(kiosk.post('/api/device/enroll/', payload, content_type='application/json').status_code, 401)
        payload['enrollment_token'] = issue.context['token']
        self.assertEqual(kiosk.post('/api/device/enroll/', {**payload, 'school_code':self.other.code}, content_type='application/json').status_code, 403)
        enroll_payload = {
            **payload,
            'manufacturer': 'Xiaomi',
            'hardware_model': 'Pad 6',
            'os_version': 'Android 14',
            'serial_number': 'REAL-SN-9001',
            'battery_level': 88,
            'signal_strength': 'Wi-Fi (-52 dBm)',
            'kiosk_mode_locked': True,
        }
        response = kiosk.post('/api/device/enroll/', enroll_payload, content_type='application/json')
        self.assertEqual(response.status_code, 200)
        enrolled_json = response.json()
        self.assertEqual(enrolled_json['hardware_model'], 'Pad 6')
        self.assertNotIn('manufacturer', enrolled_json)
        self.assertNotIn('os_version', enrolled_json)
        self.assertNotIn('app_version', enrolled_json)
        token = enrolled_json['device_token']
        self.assertEqual(kiosk.post('/api/device/enroll/', payload, content_type='application/json').status_code, 401)
        config = f'/api/device/{device.device_id}/config/'
        self.assertEqual(kiosk.get(config).status_code, 401)
        headers = {'HTTP_X_DEVICE_TOKEN':token}
        cfg_json = kiosk.get(config, **headers).json()
        self.assertCountEqual(cfg_json['assigned_students'], [self.student.code, second.code])
        self.assertEqual(cfg_json['hardware_model'], 'Pad 6')

        hb_bad = kiosk.post(
            '/api/v1/kiosk/device/heartbeat/',
            {'device_id': device.device_id, 'battery_level': 150},
            content_type='application/json', **headers,
        )
        self.assertEqual(hb_bad.status_code, 400)
        hb_ok = kiosk.post(
            '/api/v1/kiosk/device/heartbeat/',
            {'device_id': device.device_id, 'battery_level': 79, 'signal_strength': 'Wi-Fi (-55 dBm)'},
            content_type='application/json', **headers,
        )
        self.assertEqual(hb_ok.status_code, 200)
        device.refresh_from_db()
        self.assertEqual(device.manufacturer, 'Xiaomi')
        self.assertEqual(device.hardware_model, 'Pad 6')
        self.assertEqual(device.os_version, 'Android 14')
        self.assertEqual(device.serial_number, 'REAL-SN-9001')
        self.assertEqual(device.app_version, '')
        self.assertEqual(device.battery_level, 79)
        self.assertEqual(device.signal_strength, 'Wi-Fi (-55 dBm)')
        self.assertTrue(device.kiosk_mode_locked)
        detail = self.client.get(f'/super-admin/devices/details.html?id={device.device_id}')
        self.assertContains(detail, 'Xiaomi Pad 6')
        self.assertContains(detail, 'Android 14')
        self.assertContains(detail, '79%')

        from unittest.mock import patch
        from .calling_services import CallingScheduleEngine
        with patch.object(CallingScheduleEngine, 'is_call_allowed', return_value=(True, '', 'allowed')):
            for student in (self.student, second):
                login = {
                    'device_id': device.device_id,
                    'student_code': int(student.calling_code) if student is second else student.calling_code,
                    'pin': student.pin,
                }
                auth = kiosk.post('/api/student/auth/', login, content_type='application/json', **headers)
                self.assertEqual(auth.status_code, 200, auth.content)
                call = {'device_id':device.device_id, 'student_code':student.code, 'dialed_number':student.primary_phone}
                response = kiosk.post('/api/call/authorize/', call, content_type='application/json',
                                      HTTP_AUTHORIZATION=f'Bearer {auth.json()["session_token"]}', **headers)
                self.assertEqual(response.status_code, 200, response.content)

        self.client.post(device_action, {'device_id':device.device_id, 'action':'block'})
        self.assertEqual(kiosk.post('/api/device/heartbeat/', {'device_id':device.device_id},
                                   content_type='application/json', **headers).status_code, 401)
        self.assertEqual(kiosk.get(config, **headers).status_code, 401)
        device.refresh_from_db()
        self.assertEqual(device.status, 'Maintenance')


class AuditRegressionTests(TestCase):
    def setUp(self):
        from django.contrib.auth.models import User
        from .models import Franchise, School, SchoolAdminProfile

        self.hq = User.objects.create_superuser('audit_hq', 'hq@example.com', 'pass12345')
        self.fr_user = User.objects.create_user('audit_fr', 'fr@example.com', 'pass12345')
        self.franchise = Franchise.objects.create(
            code='FRN-AUD-1',
            name='Audit Territory',
            partner_contact='Partner One',
            email='fr@example.com',
            user=self.fr_user,
        )
        self.school = School.objects.create(
            code='SCH-AUD-1',
            name='Audit Campus',
            city='Dehradun',
            franchise=self.franchise,
            admin_name='Principal Audit',
            admin_email='principal@example.com',
        )
        self.sa_user = User.objects.create_user('audit_sa', 'principal@example.com', 'pass12345')
        self.admin_profile = SchoolAdminProfile.objects.create(
            user=self.sa_user,
            school=self.school,
            admin_id='ADM-AUD-1',
            name='Principal Audit',
            email='principal@example.com',
            status='Active',
        )

    def test_student_export_csv_handles_call_records(self):
        from .models import CallRecord, Guardian, Student

        student = Student.objects.create(
            code='STU-AUD-1',
            calling_code='8901',
            name='Rohan Verma',
            school=self.school,
            class_name='Grade 10',
            guardian_name='Suresh Verma',
            primary_phone='+919810100001',
        )
        guardian = Guardian.objects.create(
            school=self.school,
            student=student,
            code='GRD-AUD-1',
            name='Suresh Verma',
            relation='Father',
            father_phone='+919810100001',
        ) if hasattr(Guardian, 'father_phone') else Guardian.objects.create(
            school=self.school,
            student=student,
            code='GRD-AUD-1',
            name='Suresh Verma',
            relation='Father',
        )
        CallRecord.objects.create(
            call_id='CAL-AUD-001',
            school=self.school,
            student=student,
            guardian=guardian,
            destination_number='+919810100001',
            call_type='Father',
            duration_seconds=90,
            minutes_deducted=2,
            call_status='Completed',
        )

        self.client.force_login(self.sa_user)
        res = self.client.get(f'/school-admin/students/export.csv?id={student.code}')
        self.assertEqual(res.status_code, 200)
        body = res.content.decode('utf-8')
        self.assertIn('+919810100001', body)
        self.assertIn('Suresh Verma', body)

    def test_franchise_zero_measured_minutes(self):
        from .models import Student

        Student.objects.create(
            code='STU-FR-1',
            calling_code='8902',
            name='Kabir Singh',
            school=self.school,
            class_name='Grade 9',
            guardian_name='Raj Singh',
            primary_phone='+919810100002',
        )

        self.client.force_login(self.fr_user)
        schools_res = self.client.get('/franchise/schools/')
        self.assertEqual(schools_res.status_code, 200)
        self.assertIn('"callingMinutes": 0', schools_res.content.decode('utf-8'))

        reports_res = self.client.get('/franchise/reports/')
        self.assertEqual(reports_res.status_code, 200)
        self.assertEqual(reports_res.context['total_minutes'], 0)

        csv_res = self.client.get('/franchise/reports/export.csv')
        self.assertEqual(csv_res.status_code, 200)
        self.assertIn(',0,', csv_res.content.decode('utf-8'))

    def test_super_admin_device_toggle_admin_edit_and_settings(self):
        import json
        from .models import KioskDevice

        device = KioskDevice.objects.create(
            device_id='DEV-AUD-1',
            school=self.school,
            name='Audit Booth 1',
            status='Online',
        )

        self.client.force_login(self.hq)
        toggle_one = self.client.post(
            '/super-admin/devices/status/',
            data=json.dumps({'device_id': device.device_id, 'status': 'Blocked'}),
            content_type='application/json',
        )
        self.assertEqual(toggle_one.status_code, 200)
        device.refresh_from_db()
        self.assertEqual(device.status, 'Maintenance')

        toggle_bulk = self.client.post(
            '/super-admin/devices/status/',
            data=json.dumps({'ids': [device.device_id], 'status': 'Active'}),
            content_type='application/json',
        )
        self.assertEqual(toggle_bulk.status_code, 200)
        device.refresh_from_db()
        self.assertEqual(device.status, 'Offline')

        toggle_suspend = self.client.post(
            '/super-admin/devices/status/',
            data=json.dumps({'ids': [device.device_id], 'status': 'Suspended'}),
            content_type='application/json',
        )
        self.assertEqual(toggle_suspend.status_code, 200)
        device.refresh_from_db()
        self.assertEqual(device.status, 'Maintenance')

        edit_get = self.client.get(f'/super-admin/school-admins/edit.html?id={self.admin_profile.admin_id}')
        self.assertEqual(edit_get.status_code, 200)
        html = edit_get.content.decode('utf-8')
        self.assertIn(f'action="edit.html?id={self.admin_profile.admin_id}"', html)
        self.assertNotIn('Dr. Arthur Pendelton', html)

        edit_post = self.client.post(
            f'/super-admin/school-admins/edit.html?id={self.admin_profile.admin_id}',
            {
                'id': self.admin_profile.admin_id,
                'name': 'Principal Meera',
                'designation': 'Campus Head',
                'email': 'meera@example.com',
                'phone': '+919800000000',
                'status': 'Active',
            },
        )
        self.assertEqual(edit_post.status_code, 302)
        self.admin_profile.refresh_from_db()
        self.assertEqual(self.admin_profile.name, 'Principal Meera')

        gen_post = self.client.post(
            '/super-admin/settings/general.html',
            {'admin_name': 'Director HQ', 'admin_email': 'director@example.com'},
        )
        self.assertEqual(gen_post.status_code, 302)
        self.hq.refresh_from_db()
        self.assertEqual(self.hq.email, 'director@example.com')

        notif_get = self.client.get('/super-admin/settings/notifications.html')
        self.assertEqual(notif_get.status_code, 200)
        self.assertIn('notification_logs', notif_get.context)

    def test_student_refresh_rotates_active_session_and_rejects_expired(self):
        import json
        from datetime import timedelta
        from django.utils import timezone
        from .models import DeviceAssignment, KioskDevice, Student

        enroll = self.client.post(
            '/api/device/enroll/',
            data=json.dumps({
                'device_id': 'DEV-REF-01',
                'name': 'Pixel 8',
                'allowed_gender': 'Male',
                'school_code': self.school.code,
            }),
            content_type='application/json',
        )
        self.assertEqual(enroll.status_code, 200)
        device_token = enroll.json()['device_token']
        device = KioskDevice.objects.get(device_id='DEV-REF-01')

        student = Student.objects.create(
            code='STU-REF-1',
            calling_code='5511',
            name='Kabir Singh',
            gender='Male',
            school=self.school,
            class_name='Grade 10',
            guardian_name='Raj Singh',
            primary_phone='+919810100099',
            pin='',
            validity_expiry=timezone.localdate() + timedelta(days=30),
        )
        DeviceAssignment.objects.create(school=self.school, student=student, device=device, assigned_by='Principal Audit')

        auth = self.client.post(
            '/api/student/auth/',
            data=json.dumps({'device_id': 'DEV-REF-01', 'student_code': 'STU-REF-1'}),
            content_type='application/json',
            HTTP_X_DEVICE_TOKEN=device_token,
        )
        self.assertEqual(auth.status_code, 200)
        old_token = auth.json()['session_token']

        refreshed = self.client.post(
            '/api/student/refresh/',
            data=json.dumps({'device_id': 'DEV-REF-01', 'student_code': 'STU-REF-1'}),
            content_type='application/json',
            HTTP_X_DEVICE_TOKEN=device_token,
            HTTP_AUTHORIZATION=f'Bearer {old_token}',
        )
        self.assertEqual(refreshed.status_code, 200)
        new_token = refreshed.json()['session_token']
        self.assertNotEqual(new_token, old_token)
        self.assertEqual(refreshed.json()['expires_in_seconds'], 900)

        # Old token must no longer work
        old_profile = self.client.get(
            '/api/student/STU-REF-1/profile/',
            HTTP_X_DEVICE_TOKEN=device_token,
            HTTP_AUTHORIZATION=f'Bearer {old_token}',
        )
        self.assertEqual(old_profile.status_code, 401)

        # New token works
        new_profile = self.client.get(
            '/api/student/STU-REF-1/profile/',
            HTTP_X_DEVICE_TOKEN=device_token,
            HTTP_AUTHORIZATION=f'Bearer {new_token}',
        )
        self.assertEqual(new_profile.status_code, 200)

        # Expired session cannot be refreshed
        Student.objects.filter(pk=student.pk).update(
            session_started_at=timezone.now() - timedelta(minutes=16)
        )
        expired_refresh = self.client.post(
            '/api/v1/kiosk/student/refresh/',
            data=json.dumps({'device_id': 'DEV-REF-01', 'student_code': 'STU-REF-1'}),
            content_type='application/json',
            HTTP_X_DEVICE_TOKEN=device_token,
            HTTP_AUTHORIZATION=f'Bearer {new_token}',
        )
        self.assertEqual(expired_refresh.status_code, 401)
        self.assertEqual(expired_refresh.json()['error'], 'SESSION_EXPIRED')

    def test_student_call_history_post_saves_record_and_returns_in_get(self):
        import json
        from datetime import timedelta
        from django.utils import timezone
        from .models import CallRecord, DeviceAssignment, Guardian, KioskDevice, Student

        enroll = self.client.post(
            '/api/device/enroll/',
            data=json.dumps({
                'device_id': 'DEV-HIS-01',
                'name': 'Pixel 8',
                'allowed_gender': 'Male',
                'school_code': self.school.code,
            }),
            content_type='application/json',
        )
        device_token = enroll.json()['device_token']
        device = KioskDevice.objects.get(device_id='DEV-HIS-01')

        student = Student.objects.create(
            code='STU-HIS-1',
            calling_code='5522',
            name='Aarav Mehta',
            gender='Male',
            school=self.school,
            class_name='Grade 10',
            guardian_name='Raj Mehta',
            primary_phone='+919810100088',
            pin='',
            validity_expiry=timezone.localdate() + timedelta(days=30),
        )
        Guardian.objects.create(
            code='GRD-HIS-1',
            school=self.school,
            student=student,
            name='Raj Mehta',
            father_phone='+919810100088',
            status='Active',
        )
        DeviceAssignment.objects.create(school=self.school, student=student, device=device, assigned_by='Principal Audit')

        auth = self.client.post(
            '/api/student/auth/',
            data=json.dumps({'device_id': 'DEV-HIS-01', 'student_code': 'STU-HIS-1'}),
            content_type='application/json',
            HTTP_X_DEVICE_TOKEN=device_token,
        )
        session_token = auth.json()['session_token']

        post_res = self.client.post(
            '/api/student/STU-HIS-1/history/',
            data=json.dumps({
                'call': {
                    'call_id': 'CAL-POST-TEST-1',
                    'parent_id': 'GRD-HIS-1',
                    'date': '2026-12-05',
                    'time': '16:25:00',
                    'call_duration': 150,
                    'call_connected': True,
                    'call_end': '16:27:30',
                }
            }),
            content_type='application/json',
            HTTP_X_DEVICE_TOKEN=device_token,
            HTTP_AUTHORIZATION=f'Bearer {session_token}',
        )
        self.assertEqual(post_res.status_code, 201, post_res.content)
        self.assertEqual(post_res.json()['status'], 'saved')
        self.assertEqual(post_res.json()['call']['call_id'], 'CAL-POST-TEST-1')
        self.assertEqual(post_res.json()['call']['parent_id'], 'GRD-HIS-1')
        self.assertTrue(CallRecord.objects.filter(call_id='CAL-POST-TEST-1').exists())

        get_res = self.client.get(
            '/api/student/STU-HIS-1/history/',
            HTTP_X_DEVICE_TOKEN=device_token,
            HTTP_AUTHORIZATION=f'Bearer {session_token}',
        )
        self.assertEqual(get_res.status_code, 200)
        self.assertEqual(get_res.json()['history'][0]['call_id'], 'CAL-POST-TEST-1')

    def test_student_codes_rotate_updates_only_selected_student(self):
        import json
        from .models import Student

        s1 = Student.objects.create(
            code='STU-ROT-1', calling_code='4101', name='First Student', school=self.school,
            class_name='Grade 8', guardian_name='Parent One', primary_phone='+919810100101',
        )
        s2 = Student.objects.create(
            code='STU-ROT-2', calling_code='4102', name='Second Student', school=self.school,
            class_name='Grade 8', guardian_name='Parent Two', primary_phone='+919810100102',
        )
        self.client.force_login(self.sa_user)
        res = self.client.post(
            '/school-admin/student-codes/',
            data=json.dumps({'student_id': s1.code, 'action': 'rotate'}),
            content_type='application/json',
            HTTP_X_REQUESTED_WITH='XMLHttpRequest',
        )
        self.assertEqual(res.status_code, 200)
        s1.refresh_from_db()
        s2.refresh_from_db()
        self.assertNotEqual(s1.calling_code, '4101')
        self.assertEqual(s2.calling_code, '4102')
