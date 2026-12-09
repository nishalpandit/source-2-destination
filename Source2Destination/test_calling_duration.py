from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse

from .calling_services import CallAuthorizationEngine
from .models import AcademicClass, CallRecord, CampusDurationRule, School, SchoolAdminProfile, Student


class CallingDurationTests(TestCase):
    def setUp(self):
        self.school = School.objects.create(code='DURATION', name='Duration School', billing_plan_type='pay_per_minute')
        other_school = School.objects.create(code='OTHER', name='Other School')
        user = User.objects.create_user('duration-admin')
        SchoolAdminProfile.objects.create(user=user, school=self.school, admin_id='DURATION-ADMIN')
        self.client.force_login(user)
        self.grade = AcademicClass.objects.create(school=self.school, code='CLS-A', name='Grade 8')
        self.foreign_grade = AcademicClass.objects.create(school=other_school, code='CLS-B', name='Other School Grade')
        self.url = reverse('source2destination:school_admin_calling_duration')

    def test_only_school_classes_and_valid_limits_can_be_saved(self):
        response = self.client.get(self.url)
        self.assertContains(response, 'Grade 8')
        self.assertNotContains(response, 'Other School Grade')
        foreign = self.client.post(self.url, {'scope': self.foreign_grade.pk, 'max_call': 5, 'daily_limit': 10})
        self.assertEqual(foreign.status_code, 404)
        invalid = self.client.post(self.url, {'scope': self.grade.pk, 'max_call': 8, 'daily_limit': 6})
        self.assertContains(invalid, 'The per-call limit must fit within the daily limit.')
        self.assertFalse(CampusDurationRule.objects.exists())

    def test_saved_limits_reload_and_apply_to_calls(self):
        self.client.post(self.url, {'scope': '', 'max_call': 10, 'daily_limit': 16})
        response = self.client.post(self.url, {'scope': self.grade.pk, 'max_call': 6, 'daily_limit': 9}, follow=True)
        self.assertEqual(response.context['form']['max_call'].value(), 6)
        self.assertEqual(response.context['form']['daily_limit'].value(), 9)
        self.assertEqual(CampusDurationRule.objects.get(academic_class=self.grade).daily_cumulative_limit, 9)
        student = Student.objects.create(school=self.school, name='Student', code='DURATION-STU',
                                         calling_code='DURATION-CALL', class_name='Grade 8',
                                         primary_phone='9876543210', wallet_balance=50)
        with patch('Source2Destination.calling_services.CallingScheduleEngine.is_call_allowed',
                   return_value=(True, '', 'allowed')):
            self.assertEqual(CallAuthorizationEngine.authorize_call(student, student.primary_phone)[:2], (True, 360))
            record = CallRecord.objects.create(school=self.school, student=student, call_id='DURATION-USED',
                                               destination_number=student.primary_phone, minutes_deducted=7)
            self.assertEqual(CallAuthorizationEngine.authorize_call(student, student.primary_phone)[:2], (True, 120))
            record.minutes_deducted = 9
            record.save(update_fields=['minutes_deducted'])
            self.assertEqual(CallAuthorizationEngine.authorize_call(student, student.primary_phone)[:2], (False, 0))
