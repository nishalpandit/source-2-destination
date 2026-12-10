"""Shared validation and persistence for role-scoped validity extensions."""

import json
from datetime import timedelta

from django.core.exceptions import ValidationError
from django.db import transaction
from django.http import Http404, JsonResponse
from django.utils import timezone

from .access import scoped_record
from .calling_services import CallingDurationEngine, ValidityService
from .input_validation import read_date, read_integer
from .models import ValidityExtensionLog


@transaction.atomic
def extend_student_validity(request, eligible_students, *, default_days=90):
    if request.method != 'POST':
        return JsonResponse({'error': 'POST_REQUIRED'}, status=405)
    if request.content_type == 'application/json':
        try:
            data = json.loads(request.body)
        except ValueError:
            data = None
        if not isinstance(data, dict):
            return JsonResponse({'error': 'INVALID_EXTENSION_DAYS', 'message': 'Enter a valid extension.'}, status=400)
    else:
        data = request.POST

    date_extension = 'validity_expiry' in data
    try:
        if date_extension:
            expiry = read_date(data['validity_expiry'], 'New expiry date', required=True)
        else:
            days = next((data[key] for key in ('days', 'extension_days', 'days_to_extend') if key in data), default_days)
            days = read_integer(days, 'Extension duration (days)', 1, 365)
    except ValidationError as exc:
        error = 'INVALID_EXPIRY_DATE' if date_extension else 'INVALID_EXTENSION_DAYS'
        return JsonResponse({'error': error, 'message': exc.messages[0]}, status=400)
    identifier = data.get('student_id') or data.get('student_code') or data.get('id')
    try:
        student = scoped_record(eligible_students.select_for_update(), identifier, 'code', 'calling_code')
    except Http404:
        return JsonResponse({'error': 'STUDENT_NOT_FOUND'}, status=404)

    today = timezone.localdate(timezone=CallingDurationEngine._school_tz(student))
    base_date = max(student.validity_expiry or today, today)
    if date_extension:
        days = (expiry - base_date).days
        if not 1 <= days <= 365:
            return JsonResponse({
                'error': 'INVALID_EXPIRY_DATE',
                'message': 'Select an expiry date up to 365 days after the later of today and the current expiry.',
            }, status=400)
    else:
        try:
            expiry = base_date + timedelta(days=days)
        except OverflowError:
            return JsonResponse({'error': 'INVALID_EXPIRY_DATE', 'message': 'Expiry exceeds the valid date range.'}, status=400)
    student.validity_expiry = expiry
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
