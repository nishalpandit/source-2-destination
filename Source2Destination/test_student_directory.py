from django.test import TestCase
from django.contrib.auth.models import User
from .models import School, SchoolAdminProfile, Student


class StudentDirectoryTests(TestCase):
    def setUp(self):
        self.school = School.objects.create(code='DIR-A', name='Directory school', enrolled_students=500, active_students=400)
        self.other = School.objects.create(code='DIR-B', name='Other school')
        self.user = User.objects.create_user('directory-school')
        SchoolAdminProfile.objects.create(user=self.user, school=self.school, admin_id='DIR-ADMIN')
        self.admin = User.objects.create_user('directory-super', is_superuser=True)

    def test_enrollment_is_persisted_and_list_is_school_scoped(self):
        self.client.force_login(self.user)
        response = self.client.post('/school-admin/students/add.html', {'name':'New directory student', 'guardian_name':'Guardian', 'primary_phone':'9876543210'})
        self.assertRedirects(response, '/school-admin/students/list.html')
        student = Student.objects.get(name='New directory student')
        self.assertEqual(student.school, self.school)
        Student.objects.create(school=self.other, code='OTHER-STUDENT', calling_code='OTHER-CALL', name='Other student')
        response = self.client.get('/school-admin/students/list.html?school_code=DIR-B')
        rows = response.context['directory_students']
        self.assertEqual([r['name'] for r in rows], ['New directory student'])
        self.assertEqual(response.context['total_students'], 1)
        self.assertNotContains(response, 'data-s2d-form')

    def test_empty_school_ignores_cached_counts_and_demo_data(self):
        self.client.force_login(self.admin)
        response = self.client.get('/super-admin/schools/details.html?id=DIR-A')
        self.assertEqual(response.context['student_count'], 0)
        self.assertEqual(response.context['active_student_count'], 0)
        self.assertContains(response, 'No students enrolled in this school.')
        self.assertNotContains(response, 'js/demo-data.js')
        self.assertNotContains(response, 'SUB-9001')
        self.assertNotContains(response, '684 / 750')
        listing = self.client.get('/super-admin/schools/list.html')
        import json
        rows = json.loads(listing.context['schools_json'])
        self.assertEqual(next(r for r in rows if r['code']=='DIR-A')['students'],0)

    def test_admin_school_details_only_show_own_students(self):
        Student.objects.create(school=self.school, code='OWN', calling_code='OWN', name='Own student')
        Student.objects.create(school=self.other, code='OTHER', calling_code='OTHER', name='Other student')
        self.client.force_login(self.admin)
        response = self.client.get('/super-admin/schools/details.html?id=DIR-A')
        self.assertContains(response, 'Own student')
        self.assertNotContains(response, 'Other student')
        self.assertEqual(response.context['student_count'],1)
