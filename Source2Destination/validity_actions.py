"""Shared validation and persistence for role-scoped validity extensions."""

import json
from datetime import timedelta

from django.db import transaction
from django.http import Http404, JsonResponse
from django.utils import timezone

from .access import scoped_record
from .calling_services import CallingDurationEngine, ValidityService
from .models import ValidityExtensionLog


@transaction.atomic
def extend_student_validity(request, eligible_students):
    if request.method != 'POST':
        return JsonResponse({'error': 'POST_REQUIRED'}, status=405)
    try:
        data = json.loads(request.body) if request.content_type == 'application/json' else request.POST
        days = int(data.get('days') or data.get('extension_days') or 90)
    except (AttributeError, TypeError, ValueError):
        return JsonResponse({'error': 'INVALID_EXTENSION_DAYS'}, status=400)
    if not 1 <= days <= 365:
        return JsonResponse({'error': 'INVALID_EXTENSION_DAYS'}, status=400)
    identifier = data.get('student_id') or data.get('student_code') or data.get('id')
    try:
        student = scoped_record(eligible_students.select_for_update(), identifier, 'code', 'calling_code')
    except Http404:
        return JsonResponse({'error': 'STUDENT_NOT_FOUND'}, status=404)

    today = timezone.localdate(timezone=CallingDurationEngine._school_tz(student))
    student.validity_expiry = max(student.validity_expiry or today, today) + timedelta(days=days)
    student.save(update_fields=['validity_expiry'])
    reason = str(data.get('reason') or f'Administrative {days}-day extension').strip()[:255]
    ValidityExtensionLog.objects.create(
        school=student.school, target_type=f'Student {student.code}', days_extended=days, reason=reason,
    )
    status = ValidityService.evaluate(student)
    return JsonResponse({
        'status': 'success', 'student_code': student.code, 'new_expiry': student.validity_expiry.isoformat(),
        'validity_status': status['status'], 'days_left': status['days_left'],
        'message': f'Extended validity through {student.validity_expiry}.',
    })
