from datetime import datetime, time
from zoneinfo import ZoneInfo
from django.test import TestCase
from django.contrib.auth.models import Permission, User
from .models import School, SchoolAdminProfile, Student, CallingScheduleRule
from .calling_services import CallingScheduleEngine


class CallingScheduleTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.school = School.objects.create(code='SCHEDULE-A', name='School A')
        cls.other = School.objects.create(code='SCHEDULE-B', name='School B')
        cls.admin = User.objects.create_user('schedule-admin', is_staff=True)
        cls.admin.user_permissions.add(Permission.objects.get(
            content_type__app_label='Source2Destination', codename='change_callingschedulerule',
        ))
        cls.user = User.objects.create_user('schedule-school')
        SchoolAdminProfile.objects.create(user=cls.user, school=cls.school, admin_id='SCHEDULE-ADMIN', name='School Admin')
        cls.student = Student.objects.create(school=cls.school, code='SCHEDULE-STUDENT', calling_code='TEST-SCHEDULE', name='Student')

    def payload(self, **changes):
        data = dict(action='save', name='Evening', days_of_week=['MON', 'TUE'], start_time='17:00', end_time='20:00', policy_type='allowed', is_active='on')
        data.update(changes)
        return data

    def test_school_create_edit_delete_and_scope(self):
        self.client.force_login(self.user)
        url = '/school-admin/calling-schedules/'
        response = self.client.post(url + '?school_code=SCHEDULE-B', self.payload(school=self.other.pk))
        self.assertEqual(response.status_code, 302)
        rule = CallingScheduleRule.objects.get(name='Evening')
        self.assertEqual(rule.school, self.school)
        self.assertContains(self.client.get(url), 'Evening')
        self.assertEqual(self.client.post(url, self.payload(rule_id=rule.pk, name='Updated')).status_code, 302)
        rule.refresh_from_db()
        self.assertEqual(rule.name, 'Updated')
        foreign = CallingScheduleRule.objects.create(school=self.other, name='Foreign', start_time=time(8), end_time=time(9))
        self.assertEqual(self.client.post(url, self.payload(rule_id=foreign.pk)).status_code, 404)
        self.assertEqual(self.client.post(url, {'action': 'delete', 'rule_id': foreign.pk}).status_code, 404)
        self.assertEqual(self.client.post(url, {'action': 'delete', 'rule_id': rule.pk}).status_code, 302)
        self.assertFalse(CallingScheduleRule.objects.filter(pk=rule.pk).exists())

    def test_super_admin_global_and_school_rules(self):
        self.client.force_login(self.admin)
        url = '/super-admin/calling-schedules/'
        self.assertEqual(self.client.post(url, self.payload()).status_code, 302)
        self.assertTrue(CallingScheduleRule.objects.filter(school=None).exists())
        self.assertEqual(self.client.post(url + f'?school={self.school.pk}', self.payload(name='School override')).status_code, 302)
        self.assertContains(self.client.get(url + f'?school={self.school.pk}'), 'School override')
        self.assertContains(self.client.get(url), 'Evening')

    def test_validation_and_authorization(self):
        self.assertEqual(self.client.get('/super-admin/calling-schedules/').status_code, 302)
        self.client.force_login(self.user)
        url = '/school-admin/calling-schedules/'
        self.assertContains(self.client.post(url, self.payload(start_time='bad')), 'Enter a valid time')
        self.assertContains(self.client.post(url, self.payload(days_of_week=['INVALID'])), 'Select a valid choice')
        self.assertContains(self.client.post(url, self.payload(end_time='17:00')), 'Start and end times must differ')
        self.assertFalse(CallingScheduleRule.objects.exists())
        self.assertEqual(self.client.post('/super-admin/calling-schedules/', self.payload()).status_code, 302)
        self.assertFalse(CallingScheduleRule.objects.exists())

    def test_engine_inheritance_override_boundary_overnight_and_priority(self):
        baseline = CallingScheduleRule.objects.create(name='Baseline', start_time=time(8), end_time=time(22), days_of_week='ALL')
        def check(day, hour, minute=0):
            return CallingScheduleEngine.is_call_allowed(self.student, datetime(2026, 12, day, hour, minute, tzinfo=ZoneInfo('Asia/Kolkata')))
        self.assertTrue(check(7, 9)[0])  # Monday
        override = CallingScheduleRule.objects.create(school=self.school, name='Overnight', start_time=time(21), end_time=time(2), days_of_week='MON')
        self.assertFalse(check(7, 9)[0])
        self.assertTrue(check(7, 21)[0])
        self.assertTrue(check(8, 1)[0])
        self.assertFalse(check(8, 2)[0])
        self.assertFalse(check(9, 1)[0])
        CallingScheduleRule.objects.create(school=self.school, name='Curfew', start_time=time(22), end_time=time(23), days_of_week='MON', policy_type='restricted')
        self.assertEqual(check(7, 22)[2], 'restricted')
        override.is_active = False
        override.save()
        self.assertFalse(check(7, 9)[0])

    def test_student_exception_persists_and_is_scoped(self):
        self.client.force_login(self.user)
        url = '/school-admin/calling-schedules/'
        response = self.client.post(url, dict(action='exception', student_id=self.student.pk, start_time='06:00', end_time='07:00', valid_until='2099-01-01', reason='Guardian timezone'))
        self.assertEqual(response.status_code, 302)
        exception = self.student.schedule_exceptions.get()
        self.assertEqual(exception.allowed_window, '06:00-07:00')
        self.assertContains(self.client.get(url), 'Guardian timezone')
        foreign_student = Student.objects.create(school=self.other, code='FOREIGN', calling_code='FOREIGN', name='Foreign')
        self.assertEqual(self.client.post(url, dict(action='exception', student_id=foreign_student.pk)).status_code, 404)
        self.assertEqual(self.client.post(url, dict(action='delete_exception', exception_id=exception.pk)).status_code, 302)
