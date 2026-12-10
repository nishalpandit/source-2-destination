"""Kiosk registration credentials and shared device eligibility rules."""

import hashlib
import hmac
import secrets
from datetime import timedelta

from django.utils import timezone

from .models import Student


def token_digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def token_matches(value, digest):
    return bool(isinstance(value, str) and 32 <= len(value) <= 128 and digest
                and hmac.compare_digest(token_digest(value), digest))


def issue_enrollment_token(device):
    token = secrets.token_urlsafe(32)
    device.enrollment_token_digest = token_digest(token)
    device.enrollment_expires_at = timezone.now() + timedelta(minutes=15)
    device.save(update_fields=['enrollment_token_digest', 'enrollment_expires_at'])
    return token


def revoke_device_credentials(device):
    device.api_token_digest = ''
    device.enrollment_token_digest = ''
    device.enrollment_expires_at = None
    device.save(update_fields=['api_token_digest', 'enrollment_token_digest', 'enrollment_expires_at'])
    Student.objects.filter(session_device_id=device.device_id).update(
        active_session_token=None, session_started_at=None, session_device_id='',
    )


def device_enabled(device):
    return bool(device and device.school_id and device.school.status == 'Active' and device.status != 'Maintenance')


def device_eligibility(device, student):
    if not device_enabled(device) or device.school_id != student.school_id:
        return 'DEVICE_NOT_AVAILABLE'
    if device.allowed_gender in ('Male', 'Female') and student.gender.casefold() != device.allowed_gender.casefold():
        return 'GENDER_MISMATCH'
    assignments = device.assigned_students.values_list('pk', flat=True)
    if assignments.exists():
        return None if assignments.filter(pk=student.pk).exists() else 'HARDWARE_MISMATCH'
    if device.assigned_student_id:
        return None if device.assigned_student_id == student.pk else 'HARDWARE_MISMATCH'
    if device.assignment_type == 'Student':
        return 'HARDWARE_MISMATCH'
    return None
