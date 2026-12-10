from datetime import date, timedelta
from io import BytesIO
import uuid

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase, override_settings
from django.utils import timezone
from openpyxl import Workbook

from .models import (
    AcademicClass, CallRecord, CampusSubscription, ClassSection, FinancialTransaction, Franchise,
    FranchiseRechargeRequest, Guardian, HostelWarden, KioskDevice, RechargePlan, School, SchoolAdminProfile,
    Student, StudentRecharge, ValidityExtensionLog,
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

    def test_creating_a_subscription_does_not_fabricate_a_payment(self):
        self.client.force_login(self.hq)
        response = self.client.post('/super-admin/subscriptions/create.html', {
            'school': self.school.code, 'planName': 'Enterprise Boarding Annual',
            'studentSeats': '100', 'deviceSeats': '10', 'expiryDate': '2027-08-15',
        })
        self.assertEqual(response.status_code, 302)
        self.assertTrue(CampusSubscription.objects.filter(school=self.school).exists())
        self.assertFalse(FinancialTransaction.objects.filter(school=self.school).exists())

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
        self.assertEqual(self.client.post(route, {**data, 'commission_rate': '12.50'}).status_code, 302)
        self.assertEqual(Franchise.objects.get(code=data['code']).user.username, data['username'])

    def test_subscription_edit_and_renew_target_the_selected_contract(self):
        self.client.force_login(self.hq)
        route = '/super-admin/subscriptions/create.html'
        data = {'school': self.school.code, 'planName': 'Campus Growth Annual', 'expiryDate': '2026-02-31'}
        response = self.client.post(route, data)
        self.assertEqual(response.status_code, 400)
        self.assertIn('expiryDate', response.context['form'].errors)
        self.assertFalse(CampusSubscription.objects.exists())

        base = date(timezone.localdate().year + 2, 3, 1)
        self.assertEqual(self.client.post(route, {**data, 'expiryDate': base.isoformat()}).status_code, 302)
        subscription = CampusSubscription.objects.get()
        edit_url = f'{route}?id={subscription.subscription_id}'
        self.assertContains(self.client.get(edit_url), 'Edit School Subscription')
        self.assertEqual(self.client.post(edit_url, {
            **data, 'expiryDate': base.isoformat(), 'studentSeats': 90,
        }).status_code, 302)
        subscription.refresh_from_db()
        self.assertEqual(subscription.student_seats, 90)
        other_contract = CampusSubscription.objects.create(
            school=self.school, subscription_id='OTHER-CONTRACT', expiry_date=base,
        )
        renewal = '/super-admin/subscriptions/renew/'
        self.assertEqual(self.client.post(renewal, {'subscription_id': subscription.subscription_id, 'years': 'abc'}).status_code, 400)
        response = self.client.post(renewal, {'subscription_id': subscription.subscription_id, 'years': 1})
        self.assertEqual(response.status_code, 200)
        subscription.refresh_from_db()
        other_contract.refresh_from_db()
        self.assertEqual(subscription.expiry_date, base.replace(year=base.year + 1))
        self.assertEqual(other_contract.expiry_date, base)
        self.assertEqual(CampusSubscription.objects.count(), 2)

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
        device = KioskDevice.objects.create(device_id='STAGED', school=self.school, name='Staged kiosk', assignment_type='Student')
        second = self.make_student(self.school, 'ST3')
        second.calling_code = '4321'
        second.save(update_fields=['calling_code'])
        device.assigned_students.add(self.student, second)
        kiosk = Client()
        payload = {'device_id': device.device_id, 'school_code': self.school.code}
        self.assertEqual(kiosk.post('/api/device/enroll/', payload, content_type='application/json').status_code, 401)
        self.client.force_login(self.hq)
        device_action = '/super-admin/devices/action/'
        issue = self.client.post(device_action, {'device_id':device.device_id, 'action':'issue_enrollment'})
        self.assertEqual(issue.headers['Cache-Control'], 'no-store')
        payload['enrollment_token'] = issue.context['token']
        self.assertEqual(kiosk.post('/api/device/enroll/', {**payload, 'school_code':self.other.code}, content_type='application/json').status_code, 403)
        response = kiosk.post('/api/device/enroll/', payload, content_type='application/json')
        token = response.json()['device_token']
        self.assertEqual(kiosk.post('/api/device/enroll/', payload, content_type='application/json').status_code, 401)
        config = f'/api/device/{device.device_id}/config/'
        self.assertEqual(kiosk.get(config).status_code, 401)
        headers = {'HTTP_X_DEVICE_TOKEN':token}
        self.assertCountEqual(kiosk.get(config, **headers).json()['assigned_students'], [self.student.code, second.code])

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
