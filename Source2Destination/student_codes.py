"""Issue new calling codes inside the existing global uniqueness boundary."""

import secrets

from django.db import IntegrityError, transaction
from django.utils import timezone

from .models import Student


class CallingCodeUnavailable(ValueError):
    pass


class SchoolCapacityReached(ValueError):
    pass


def _write_with_available_code(write):
    occupied = set(Student.objects.filter(
        calling_code__gte='1000', calling_code__lte='9999',
    ).values_list('calling_code', flat=True))
    available = [str(n) for n in range(1000, 10000) if str(n) not in occupied]
    while available:
        code = secrets.choice(available)
        try:
            with transaction.atomic():
                return write(code)
        except IntegrityError:
            # Retry a collision on the database's unique calling_code constraint only.
            if not Student.objects.filter(calling_code=code).exists():
                raise
            available.remove(code)
    raise CallingCodeUnavailable('All four-digit calling codes are in use.')


def create_student_with_code(**fields):
    school = fields.get('school')
    if school is not None and school.max_student_capacity is not None:
        if Student.objects.filter(school=school).count() >= school.max_student_capacity:
            raise SchoolCapacityReached(
                f'Maximum student capacity ({school.max_student_capacity}) reached for {school.name}.'
            )
    return _write_with_available_code(lambda code: Student.objects.create(calling_code=code, **fields))


def rotate_student_code(student, pin_policy):
    def save(code):
        student.calling_code = code
        student.pin_policy = pin_policy
        student.code_status = 'Active'
        student.code_issued_at = timezone.now()
        student.active_session_token = None
        student.session_device_id = ''
        student.session_started_at = None
        student.save(update_fields=[
            'calling_code', 'pin_policy', 'code_status', 'code_issued_at',
            'active_session_token', 'session_device_id', 'session_started_at',
        ])
        return code

    return _write_with_available_code(save)
