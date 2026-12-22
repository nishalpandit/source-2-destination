"""
API views for student mobile app and kiosk devices.
"""
import os
import secrets
import hashlib
import hmac
import json
import uuid
from datetime import timedelta
from decimal import Decimal, InvalidOperation
from django.conf import settings
from django.core.exceptions import ValidationError
from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.utils import timezone
from django.db import IntegrityError, transaction
from django.db.models import Q, Sum

from .models import (
    School, Student, Guardian, KioskDevice, DeviceAssignment, CallRecord,
    HostelWarden, RechargePlan, CallingScheduleRule, SchoolAdminProfile, PaymentOrder
)
from .calling_services import (
    CallingDurationEngine, CallingScheduleEngine, CallAuthorizationEngine, CallSessionManager,
    RechargeService, effective_billing_type, get_global_duration_rule, validity_deadline
)

from .access import accessible_schools
from .payment_gateway import (
    PaymentGatewayError, create_razorpay_order, settle_payment_order,
    verify_checkout_signature, verify_webhook_signature,
)
from .device_access import device_eligibility, device_enabled, token_digest, token_matches
from .student_codes import CallingCodeUnavailable, SchoolCapacityReached, create_student_with_code
from .input_validation import read_date, read_integer
from .headquarters_permissions import can_access_headquarters_module


def _parse_request_data(request):
    if request.content_type == 'application/json':
        try:
            data = json.loads(request.body)
            return data if isinstance(data, dict) else {}
        except (ValueError, UnicodeDecodeError):
            return {}
    return request.POST.dict() or request.GET.dict()


def _bearer(request):
    scheme, _, token = request.headers.get('Authorization', '').partition(' ')
    return token.strip() if scheme.lower() == 'bearer' else ''


def _student_session_valid(request, student):
    token = _bearer(request)
    if not (token and student.active_session_token
            and hmac.compare_digest(token.encode(), student.active_session_token.encode())
            and student.status == 'Active' and student.code_status == 'Active'
            and student.session_started_at and student.session_started_at > timezone.now() - timedelta(minutes=15)):
        return False
    device = _registered_device(request, student.session_device_id)
    return device_eligibility(device, student) is None


def _registered_device(request, device_id=None, body_token=''):
    header_token = request.headers.get('X-Device-Token', '').strip()
    token = header_token or (body_token.strip() if isinstance(body_token, str) else '')
    if not token or not (32 <= len(token) <= 128):
        return None
    qs = KioskDevice.objects.select_related('school')
    if device_id:
        device = qs.filter(device_id=device_id).first()
    else:
        device = qs.filter(api_token_digest=token_digest(token)).first()
    if device_enabled(device) and token_matches(token, device.api_token_digest):
        return device
    return None


def _signed_event(request, setting):
    secret = getattr(settings, setting, '')
    timestamp = request.headers.get('X-S2D-Timestamp', '')
    signature = request.headers.get('X-S2D-Signature', '')
    if not secret or not timestamp.isascii() or not timestamp.isdecimal() or len(timestamp) > 12:
        return False
    if abs(timezone.now().timestamp() - int(timestamp)) > 300:
        return False
    message = timestamp.encode() + b'.' + request.path.encode() + b'.' + request.body
    expected = hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()
    return signature.isascii() and hmac.compare_digest(signature, expected)


def api_status(request):
    """Health check endpoint."""
    return JsonResponse({
        "status": "online",
        "service": "Source 2 Destination Student Mobile & Kiosk API",
        "version": "2.5.0-kiosk",
        "mode": "PLAN_A_DEVICE_BINDING_ACTIVE"
    })
 

def _device_telemetry_updates(data):
    """Extract optional real hardware and runtime telemetry reported by an Android kiosk."""
    payload = dict(data.get('device_info')) if isinstance(data.get('device_info'), dict) else {}
    payload.update(data)

    string_specs = (
        ('manufacturer', ('manufacturer', 'brand'), 64),
        ('hardware_model', ('hardware_model', 'model', 'device_model'), 128),
        ('os_version', ('os_version', 'android_version'), 64),
        ('serial_number', ('serial_number', 'serial'), 64),
        ('imei', ('imei',), 64),
        ('signal_strength', ('signal_strength', 'network_type'), 64),
    )
    updates = {}
    for field, aliases, max_length in string_specs:
        for key in aliases:
            if key in payload and payload[key] not in (None, ''):
                value = payload[key]
                if not isinstance(value, str):
                    raise ValidationError(f'{key} must be text.')
                cleaned = value.strip()
                if cleaned:
                    updates[field] = cleaned[:max_length]
                break

    if 'battery_level' in payload and payload['battery_level'] not in (None, ''):
        updates['battery_level'] = read_integer(payload['battery_level'], 'Battery level', 0, 100)

    if 'kiosk_mode_locked' in payload and payload['kiosk_mode_locked'] not in (None, ''):
        locked = payload['kiosk_mode_locked']
        if isinstance(locked, bool):
            updates['kiosk_mode_locked'] = locked
        elif isinstance(locked, str) and locked.strip().lower() in ('true', 'false'):
            updates['kiosk_mode_locked'] = locked.strip().lower() == 'true'
        else:
            raise ValidationError('kiosk_mode_locked must be a boolean.')

    return updates


@csrf_exempt
@transaction.atomic
def device_enroll(request):
    """Enroll an Android kiosk device directly (or via a staged enrollment token) and return its device_token."""
    if request.method != 'POST':
        return JsonResponse({"error": "METHOD_NOT_ALLOWED"}, status=405)

    data = _parse_request_data(request)
    device_id = str(data.get('device_id') or '').strip()
    if not device_id:
        return JsonResponse({"error": "MISSING_DEVICE_ID", "message": "device_id is required."}, status=400)

    device = KioskDevice.objects.select_for_update().select_related('school').filter(device_id=device_id).first()
    if device and device.status == 'Maintenance':
        return JsonResponse({"error": "DEVICE_BLOCKED", "message": "Device is blocked."}, status=403)

    claimed_school = str(data.get('school_code') or '').strip()
    if claimed_school:
        school = School.objects.filter(code__iexact=claimed_school, status='Active').first()
        if not school:
            other_school = School.objects.filter(code__iexact=claimed_school).exists()
            if device and other_school and device.school_id:
                return JsonResponse({"error": "CAMPUS_MISMATCH"}, status=403)
            return JsonResponse({
                "error": "SCHOOL_NOT_FOUND",
                "message": f"Active school '{claimed_school}' not found."
            }, status=404 if not other_school else 403)
        if device and device.school_id != school.pk:
            return JsonResponse({"error": "CAMPUS_MISMATCH"}, status=403)
    elif device and device.school_id:
        if device.school.status != 'Active':
            return JsonResponse({"error": "DEVICE_NOT_AVAILABLE"}, status=403)
        school = device.school
    else:
        active_schools = School.objects.filter(status='Active')
        if active_schools.count() == 1:
            school = active_schools.first()
        else:
            return JsonResponse({
                "error": "MISSING_SCHOOL_CODE",
                "message": "Provide school_code when registering a device on a multi-school platform."
            }, status=400)

    now = timezone.now()
    token = data.get('enrollment_token')
    header_token = request.headers.get('X-Device-Token', '').strip()
    requires_token = bool((device and device.enrollment_token_digest) or token not in (None, ''))
    if requires_token:
        if (
            not device or not device.enrollment_expires_at
            or device.enrollment_expires_at <= now
            or not token_matches(token, device.enrollment_token_digest)
        ):
            return JsonResponse({"error": "INVALID_ENROLLMENT"}, status=401)
    elif device and device.api_token_digest and not token_matches(header_token, device.api_token_digest):
        return JsonResponse({
            "error": "ALREADY_ENROLLED",
            "message": "Device is already enrolled. Send X-Device-Token or issue a new enrollment token in Super Admin."
        }, status=401)

    try:
        telemetry = _device_telemetry_updates(data)
    except ValidationError as exc:
        return JsonResponse({"error": "INVALID_TELEMETRY", "message": exc.messages[0]}, status=400)

    raw_name = (data.get('name') or data.get('model_name') or data.get('hardware_model') or data.get('device_model') or '').strip()
    device_name = (raw_name[:128] if raw_name else (device.name if device else "Android Kiosk"))

    raw_gender_input = data.get('allowed_gender')
    if raw_gender_input not in (None, ''):
        raw_gender = str(raw_gender_input).strip().lower()
        allowed_gender = 'Male' if raw_gender == 'male' else ('Female' if raw_gender == 'female' else 'All')
    else:
        allowed_gender = device.allowed_gender if device else 'All'

    if 'hardware_model' not in telemetry and raw_name and (not device or not device.hardware_model):
        telemetry['hardware_model'] = device_name[:128]

    api_token = secrets.token_urlsafe(32)
    if device:
        for field, value in telemetry.items():
            setattr(device, field, value)
        device.name = device_name
        device.allowed_gender = allowed_gender
        if allowed_gender in ('Male', 'Female') and device.assigned_wing in ('', 'Main Hostel Wing', 'Junior & Senior Boarding', 'All Students'):
            device.assigned_wing = f"{allowed_gender} Wing"
        device.api_token_digest = token_digest(api_token)
        device.enrollment_token_digest = ''
        device.enrollment_expires_at = None
        device.last_heartbeat = now
        device.status = 'Online'
        device.save()
    else:
        device = KioskDevice.objects.create(
            device_id=device_id,
            school=school,
            name=device_name,
            allowed_gender=allowed_gender,
            assignment_type='Shared',
            assigned_wing=f"{allowed_gender} Wing" if allowed_gender in ('Male', 'Female') else 'All Students',
            hostel_block=f"{allowed_gender} Wing" if allowed_gender in ('Male', 'Female') else 'Main Block',
            api_token_digest=token_digest(api_token),
            status='Online',
            last_heartbeat=now,
            **telemetry,
        )

    Student.objects.filter(session_device_id=device.device_id).update(
        active_session_token=None, session_device_id='', session_started_at=None,
    )
    response = JsonResponse({
        "status": "success",
        "device_id": device.device_id,
        "name": device.name,
        "allowed_gender": device.allowed_gender,
        "school": school.code,
        "device_token": api_token,
        "hardware_model": device.hardware_model,
    })
    response['Cache-Control'] = 'no-store'
    return response


@csrf_exempt
def device_heartbeat(request):
    """Refresh live connectivity and hardware telemetry for the authenticated kiosk."""
    if request.method != 'POST':
        return JsonResponse({"error": "METHOD_NOT_ALLOWED"}, status=405)
    data = _parse_request_data(request)
    device_id = str(data.get('device_id') or '').strip()
    device = _registered_device(request, device_id or None, body_token=data.get('device_token'))
    if not device:
        return JsonResponse({"error": "INVALID_DEVICE_CREDENTIAL"}, status=401)
    try:
        telemetry = _device_telemetry_updates(data)
    except ValidationError as exc:
        return JsonResponse({"error": "INVALID_TELEMETRY", "message": exc.messages[0]}, status=400)
    now = timezone.now()
    updated = KioskDevice.objects.filter(pk=device.pk, api_token_digest=device.api_token_digest).exclude(
        status='Maintenance',
    ).update(last_heartbeat=now, status='Online', **telemetry)
    if not updated:
        return JsonResponse({"error": "INVALID_DEVICE_CREDENTIAL"}, status=401)
    return JsonResponse({"status": "online", "last_heartbeat": now.isoformat()})


@csrf_exempt
@transaction.atomic
def student_auth(request):
    """Authenticate student by device and student code, returning limits and contacts."""
    if request.method != "POST":
        return JsonResponse({"error": "METHOD_NOT_ALLOWED", "message": "POST required for student authentication."}, status=405)

    data = _parse_request_data(request)
    device_id = data.get('device_id', '')
    student_code = data.get('student_code') or data.get('code', '')
    if not isinstance(device_id, str):
        return JsonResponse({'error': 'INVALID_DEVICE_ID', 'message': 'device_id must be text.'}, status=400)
    if type(student_code) is int and 1000 <= student_code <= 9999:
        student_code = str(student_code)
    if not isinstance(student_code, str):
        return JsonResponse({'error': 'INVALID_STUDENT_CODE', 'message': 'Provide a student code.'}, status=400)
    device_id = device_id.strip()
    student_code = student_code.strip()
    pin = str(data.get('pin') or '').strip()

    device = _registered_device(request, device_id or None, body_token=data.get('device_token'))
    if not device:
        if not device_id and not request.headers.get('X-Device-Token') and not data.get('device_token'):
            return JsonResponse({"error": "MISSING_DEVICE_ID", "message": "device_token or device_id is required."}, status=400)
        return JsonResponse({"error": "INVALID_DEVICE_CREDENTIAL"}, status=401)

    if not student_code:
        return JsonResponse({"error": "MISSING_STUDENT_CODE", "message": "student_code is required."}, status=400)

    # Locate student within the device's school
    student = Student.objects.filter(
        Q(code=student_code) | Q(calling_code=student_code),
        school=device.school
    ).first()
    if not student:
        return JsonResponse({
            "error": "INVALID_STUDENT",
            "message": f"Student code {student_code} does not exist at {device.school.name}."
        }, status=401)

    student = Student.objects.select_for_update().select_related('school').get(pk=student.pk)
    eligibility = device_eligibility(device, student)
    if eligibility:
        return JsonResponse({"error": eligibility}, status=403)

    if student.pin and not hmac.compare_digest(student.pin.encode(), pin.encode()):
        return JsonResponse({
            "error": "INVALID_PIN",
            "message": "Incorrect PIN."
        }, status=401)

    # verify account and validity
    if student.status != 'Active' or student.code_status != 'Active':
        return JsonResponse({
            "error": "ACCOUNT_INACTIVE",
            "message": f"Student account is currently {student.status}."
        }, status=403)

    school = student.school
    billing_type = effective_billing_type(student)

    if billing_type == 'validity':
        expiry = validity_deadline(student)
        if expiry is None or expiry <= timezone.now():
            return JsonResponse({
                "error": "VALIDITY_EXPIRED",
                "message": "Validity-Based Plan has expired. Recharge required."
            }, status=403)
    else:
        if RechargeService.available_seconds(student) <= 0:
            return JsonResponse({
                "error": "BALANCE_EXHAUSTED",
                "message": "Pay-Per-Minute balance is exhausted (₹0 / 0 mins). Recharge required."
            }, status=403)

    dur_limits = CallingDurationEngine.resolve_limits(student)
    frequency_type = dur_limits.get("calling_frequency_type", "daily")
    if frequency_type == 'weekly' and dur_limits.get("weekly_calls_remaining", 0) <= 0:
        return JsonResponse({
            "error": "WEEKLY_LIMIT_REACHED",
            "message": f"Weekly calling limit reached ({dur_limits.get('weekly_call_limit')} call(s)/week allowed)."
        }, status=403)
    if frequency_type == 'daily' and dur_limits.get("daily_remaining", 0) <= 0:
        return JsonResponse({
            "error": "DAILY_LIMIT_REACHED",
            "message": "Daily calling limit reached. Calling resumes tomorrow."
        }, status=403)

    if CallSessionManager.open_calls(student, timezone.now()).exists():
        return JsonResponse({"error": "CALL_IN_PROGRESS", "message": "Wait for the call to end."}, status=409)

    session_token = f"SESS-{uuid.uuid4().hex}"

    contacts = []
    seen_numbers = set()

    def add_contact(name, phone, relation, parent_id=None):
        clean = "".join(filter(str.isdigit, str(phone or "")))
        if clean and clean not in seen_numbers:
            seen_numbers.add(clean)
            contacts.append({
                "parent_id": parent_id,
                "name": name,
                "phone": phone,
                "relation": relation,
                "authorized": True
            })

    if student.primary_phone:
        add_contact(student.guardian_name or "Father", student.primary_phone, student.guardian_relation or "Father")
    if student.secondary_phone:
        add_contact("Mother", student.secondary_phone, "Mother")

    for g in student.guardian_contacts.filter(status='Active'):
        if g.father_phone:
            add_contact(g.name or "Father", g.father_phone, "Father", g.code)
        if g.mother_phone:
            add_contact("Mother", g.mother_phone, "Mother", g.code)

    student.code_last_used = timezone.now()
    student.active_session_token = session_token
    student.session_started_at = timezone.now()
    student.session_device_id = device.device_id
    student.save(update_fields=['code_last_used', 'active_session_token', 'session_started_at', 'session_device_id'])

    return JsonResponse({
        "status": "authenticated",
        "session_token": session_token,
        "auto_logout_after_call": False,
        "student": {
            "code": student.code,
            "name": student.name,
            "remaining_minutes": dur_limits["remaining_minutes"],
            "wallet_balance": float(student.wallet_balance or 0),
            "validity_expiry": student.validity_expiry.strftime("%Y-%m-%d") if student.validity_expiry else None,
            "daily_limit_minutes": dur_limits.get("effective_daily_cap", student.daily_limit_min or 15),
            "daily_minutes_left": dur_limits.get("daily_remaining", 0),
        },
        "calling_plan": {
            "frequency_type": frequency_type,
            "daily_limit_minutes": dur_limits.get("effective_daily_cap", 15),
            "daily_minutes_left": dur_limits.get("daily_remaining", 0),
            "weekly_call_limit": dur_limits.get("weekly_call_limit", 1),
            "weekly_calls_remaining": dur_limits.get("weekly_calls_remaining", 1),
            "weekly_max_call_duration": dur_limits.get("weekly_max_call_duration", 10),
            "billing_plan_type": billing_type,
            "auto_cutoff_minutes": dur_limits.get("auto_cutoff_minutes", 5),
            "rate_per_minute": dur_limits.get("rate_per_minute", 1.0),
        },
        "max_call_seconds": dur_limits["effective_call_seconds"],
        "remaining_seconds": dur_limits["remaining_seconds"],
        "daily_remaining_seconds": dur_limits["daily_remaining_seconds"],
        "contacts": contacts,
    })


@csrf_exempt
@transaction.atomic
def student_refresh(request):
    """Rotate and extend an active student kiosk session token before it expires."""
    if request.method != "POST":
        return JsonResponse(
            {"error": "METHOD_NOT_ALLOWED", "message": "POST required for session refresh."},
            status=405,
        )

    data = _parse_request_data(request)
    device_id = data.get('device_id', '')
    if not isinstance(device_id, str):
        return JsonResponse({'error': 'INVALID_DEVICE_ID', 'message': 'device_id must be text.'}, status=400)
    device_id = device_id.strip()

    device = _registered_device(request, device_id or None, body_token=data.get('device_token'))
    if not device:
        if not device_id and not request.headers.get('X-Device-Token') and not data.get('device_token'):
            return JsonResponse({"error": "MISSING_DEVICE_ID", "message": "device_token or device_id is required."}, status=400)
        return JsonResponse({"error": "INVALID_DEVICE_CREDENTIAL"}, status=401)

    student_code = data.get('student_code') or data.get('code', '')
    if type(student_code) is int and 1000 <= student_code <= 9999:
        student_code = str(student_code)
    if not isinstance(student_code, str) or not student_code.strip():
        return JsonResponse({"error": "MISSING_STUDENT_CODE", "message": "student_code is required."}, status=400)
    student_code = student_code.strip()

    session_token = _bearer(request) or str(data.get('session_token') or '').strip()
    if not session_token:
        return JsonResponse({"error": "SESSION_EXPIRED", "require_reauth": True, "redirect_to": "login"}, status=401)

    student = Student.objects.select_for_update().select_related('school').filter(
        Q(code=student_code) | Q(calling_code=student_code),
        school=device.school,
    ).first()
    if not student:
        return JsonResponse(
            {"error": "INVALID_STUDENT", "message": f"Student code {student_code} does not exist at {device.school.name}."},
            status=401,
        )

    now = timezone.now()
    if (
        not student.active_session_token
        or not hmac.compare_digest(session_token.encode(), student.active_session_token.encode())
        or student.session_device_id != device.device_id
        or not student.session_started_at
        or student.session_started_at <= now - timedelta(minutes=15)
    ):
        return JsonResponse({"error": "SESSION_EXPIRED", "require_reauth": True, "redirect_to": "login"}, status=401)

    if student.status != 'Active' or student.code_status != 'Active':
        return JsonResponse(
            {"error": "ACCOUNT_INACTIVE", "message": f"Student account is currently {student.status}."},
            status=403,
        )

    eligibility = device_eligibility(device, student)
    if eligibility:
        return JsonResponse({"error": eligibility}, status=403)

    new_token = f"SESS-{secrets.token_urlsafe(18)}"
    student.active_session_token = new_token
    student.session_started_at = now
    student.save(update_fields=['active_session_token', 'session_started_at'])

    return JsonResponse({
        "status": "refreshed",
        "session_token": new_token,
        "expires_in_seconds": 900,
        "auto_logout_after_call": False,
        "student_code": student.code,
    })


def student_profile(request, student_code):
    """Fetch student quota, minutes balance, and calling status."""
    student = Student.objects.filter(
        Q(code=student_code) | Q(calling_code=student_code)
    ).select_related('school').first()
    if not student:
        return JsonResponse({"error": "STUDENT_NOT_FOUND", "message": "Student not found."}, status=404)

    if not _student_session_valid(request, student):
        return JsonResponse({"error": "SESSION_EXPIRED", "require_reauth": True, "redirect_to": "login"}, status=401)

    dur_limits = CallingDurationEngine.resolve_limits(student)
    allowed_in_sched, sched_reason, window_type = CallingScheduleEngine.is_call_allowed(student)

    today_usage = CallingDurationEngine.minutes_used_today(student)

    return JsonResponse({
        "status": "success",
        "student": {
            "code": student.code,
            "name": student.name,
            "remaining_minutes": dur_limits["remaining_minutes"],
            "validity_status": student.validity_status,
            "validity_expiry": student.validity_expiry.strftime("%Y-%m-%d") if student.validity_expiry else None,
            "daily_limit_minutes": dur_limits.get("effective_daily_cap", student.daily_limit_min or 30),
            "minutes_used_today": today_usage,
            "calling_allowed": allowed_in_sched,
        }
    })


def student_validity(request, student_code):
    """Check student calling validity, remaining minutes, and available recharge packs."""
    student = Student.objects.filter(
        Q(code=student_code) | Q(calling_code=student_code)
    ).select_related('school').first()
    if not student:
        return JsonResponse({"error": "STUDENT_NOT_FOUND", "message": f"Student '{student_code}' not found."}, status=404)

    if not _student_session_valid(request, student):
        return JsonResponse({"error": "SESSION_EXPIRED", "require_reauth": True, "redirect_to": "login"}, status=401)

    school = student.school
    dur_limits = CallingDurationEngine.resolve_limits(student)
    expiry = validity_deadline(student)
    validity_active = expiry is not None and expiry > timezone.now()
    prepaid = effective_billing_type(student) == 'pay_per_minute'
    is_usable = dur_limits['remaining_seconds'] > 0 if prepaid else validity_active
    validity_status = 'Active' if validity_active else ('Expired' if student.validity_expiry else 'Not set')
    days_left = (student.validity_expiry - timezone.localdate(
        timezone=CallingDurationEngine._school_tz(student)
    )).days if student.validity_expiry else None
    calling_allowed = (
        is_usable and student.status == 'Active' and student.code_status == 'Active'
        and dur_limits['effective_call_seconds'] > 0
        and (school.calling_frequency_type != 'weekly' or dur_limits['weekly_calls_remaining'] > 0)
        and CallingScheduleEngine.is_call_allowed(student)[0]
    )

    plans = RechargePlan.objects.filter(
        Q(school=school) | Q(school__isnull=True), status='Active',
    ).order_by('plan_type', 'price')
    recharge_plans = [
        {
            "plan_code": p.code,
            "plan_type": p.plan_type,
            "name": p.name,
            "price": float(p.price),
            "validity_days": p.validity_days,
            "minutes": round(float(p.price / school.rate_per_minute), 2) if p.plan_type == 'pay_per_minute' else 0,
            "auto_cutoff_minutes": None if p.plan_type == 'pay_per_minute' else 5,
            "badge": p.badge_text or ""
        }
        for p in plans
    ]
    school = student.school
    dur_limits = CallingDurationEngine.resolve_limits(student)

    return JsonResponse({
        "student_code": student.code,
        "name": student.name,
        "school": school.code if school else "",
        "calling_frequency_type": dur_limits.get("calling_frequency_type", "daily"),
        "billing_plan_type": dur_limits.get("billing_plan_type", "validity"),
        "auto_cutoff_minutes": dur_limits.get("auto_cutoff_minutes", 5),
        "rate_per_minute": dur_limits.get("rate_per_minute", 1.0),
        "validity_status": validity_status,
        "validity_expiry": student.validity_expiry.strftime("%Y-%m-%d") if student.validity_expiry else None,
        "days_remaining": days_left,
        "calling_allowed": calling_allowed,
        "remaining_minutes": dur_limits["remaining_minutes"],
        "remaining_seconds": dur_limits["remaining_seconds"],
        "daily_remaining_seconds": dur_limits["daily_remaining_seconds"],
        "weekly_calls_remaining": dur_limits["weekly_calls_remaining"],
        "wallet_balance": float(student.wallet_balance or 0),
        "recharge_required": not is_usable,
        "recharge_plans": recharge_plans
    }, status=200)


def student_schedule_verification(request, student_code):
    """Check if the student is currently allowed to make calls based on active schedule."""
    student = Student.objects.filter(
        Q(code=student_code) | Q(calling_code=student_code)
    ).select_related('school').first()
    if not student:
        return JsonResponse({"error": "STUDENT_NOT_FOUND", "message": "Student not found."}, status=404)

    if not _student_session_valid(request, student):
        return JsonResponse({"error": "SESSION_EXPIRED", "require_reauth": True, "redirect_to": "login"}, status=401)

    now = timezone.localtime()
    current_day = CallingScheduleEngine.DAY_ABBREVIATIONS[now.weekday()]
    allowed_in_sched, reason, window_type = CallingScheduleEngine.is_call_allowed(student, check_dt=now)

    school = student.school
    schedules = CallingScheduleRule.objects.filter(
        Q(school=school) | Q(school__isnull=True),
        is_active=True
    ).order_by('start_time')

    active_rule = None
    for s in schedules:
        days = [d.strip().upper() for d in s.days_of_week.split(',')]
        if current_day in days or "ALL" in days or ("MON-FRI" in s.days_of_week and current_day in ["MON", "TUE", "WED", "THU", "FRI"]):
            if s.start_time <= now.time() <= s.end_time:
                active_rule = s
                break

    schedule_list = [
        {
            "name": s.name,
            "policy_type": s.policy_type,
            "start_time": s.start_time.strftime("%H:%M"),
            "end_time": s.end_time.strftime("%H:%M"),
            "days": s.days_of_week
        }
        for s in schedules
    ]

    return JsonResponse({
        "status": "success",
        "student_code": student.code,
        "student_name": student.name,
        "school": school.name if school else "",
        "current_time": now.strftime("%H:%M"),
        "current_day": current_day,
        "calling_allowed": allowed_in_sched,
        "window_type": window_type,
        "reason": reason,
        "active_window": {
            "name": active_rule.name,
            "policy_type": active_rule.policy_type,
            "start_time": active_rule.start_time.strftime("%H:%M"),
            "end_time": active_rule.end_time.strftime("%H:%M")
        } if active_rule else None,
        "calling_schedules": schedule_list
    }, status=200)


@csrf_exempt
def student_call_history(request, student_code):
    """POST: Log a student call record. GET: Return clean call history for a student."""
    student = Student.objects.filter(
        Q(code=student_code) | Q(calling_code=student_code)
    ).select_related('school').first()
    if not student:
        return JsonResponse({"error": "STUDENT_NOT_FOUND", "message": "Student not found."}, status=404)

    if not _student_session_valid(request, student):
        return JsonResponse({"error": "SESSION_EXPIRED", "require_reauth": True, "redirect_to": "login"}, status=401)

    if request.method == "POST":
        from datetime import datetime as dt, timedelta
        import math
        payload = _parse_request_data(request)
        call_data = payload.get('call') if isinstance(payload.get('call'), dict) else payload

        call_id = str(call_data.get('call_id') or '').strip()
        if not call_id:
            call_id = f"CAL-{timezone.localtime().strftime('%Y%m%d%H%M%S')}-{secrets.token_hex(3).upper()}"

        existing = CallRecord.objects.filter(call_id=call_id).first()
        if existing:
            if existing.student_id != student.pk:
                return JsonResponse({"error": "CALL_ID_CONFLICT", "message": "call_id already belongs to another student."}, status=409)
            local_start = timezone.localtime(existing.start_time)
            local_end = timezone.localtime(existing.end_time) if existing.end_time else None
            return JsonResponse({
                "status": "saved",
                "student_code": student.code,
                "call": {
                    "call_id": existing.call_id,
                    "parent_id": existing.guardian.code if existing.guardian else None,
                    "date": local_start.strftime("%Y-%m-%d"),
                    "time": local_start.strftime("%H:%M:%S"),
                    "call_duration": existing.duration_seconds,
                    "call_connected": bool(existing.call_status == 'Completed' or existing.duration_seconds > 0),
                    "call_end": local_end.strftime("%H:%M:%S") if local_end else None,
                },
            }, status=200)

        try:
            duration_seconds = read_integer(call_data.get('call_duration', 0), 'call_duration', 0, 86400)
        except ValidationError as exc:
            return JsonResponse({"error": "INVALID_DURATION", "message": str(exc)}, status=400)

        raw_connected = call_data.get('call_connected')
        if raw_connected is None:
            connected = duration_seconds > 0
        elif isinstance(raw_connected, bool):
            connected = raw_connected
        elif isinstance(raw_connected, str) and raw_connected.strip().lower() in ('true', 'false', '1', '0'):
            connected = raw_connected.strip().lower() in ('true', '1')
        else:
            return JsonResponse({"error": "INVALID_CALL_CONNECTED", "message": "call_connected must be a boolean."}, status=400)

        parent_id = str(call_data.get('parent_id') or '').strip()
        guardian = student.guardian_contacts.filter(code__iexact=parent_id).first() if parent_id else None
        destination_number = str(call_data.get('phone') or call_data.get('destination_number') or '').strip()
        if not destination_number:
            if guardian:
                destination_number = guardian.father_phone or guardian.mother_phone or guardian.emergency_phone or ''
            else:
                destination_number = student.primary_phone or student.secondary_phone or ''

        tz = CallingDurationEngine._school_tz(student)
        now_local = timezone.localtime(timezone.now(), tz)
        date_str = str(call_data.get('date') or '').strip() or now_local.strftime("%Y-%m-%d")
        time_str = str(call_data.get('time') or '').strip() or now_local.strftime("%H:%M:%S")
        end_str = str(call_data.get('call_end') or '').strip()

        parsed_start = None
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
            try:
                parsed_start = timezone.make_aware(dt.strptime(f"{date_str} {time_str}", fmt), tz)
                break
            except ValueError:
                continue
        if parsed_start is None:
            return JsonResponse({"error": "INVALID_DATETIME", "message": "Use YYYY-MM-DD for date and HH:MM:SS for time."}, status=400)

        parsed_end = parsed_start + timedelta(seconds=duration_seconds)
        if end_str:
            for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
                try:
                    parsed_end = timezone.make_aware(dt.strptime(f"{date_str} {end_str}", fmt), tz)
                    break
                except ValueError:
                    continue

        record = CallRecord.objects.create(
            call_id=call_id,
            school=student.school,
            student=student,
            guardian=guardian,
            destination_number=destination_number[:32],
            call_type='Mother' if (guardian and guardian.mother_phone and destination_number == guardian.mother_phone) else 'Father',
            device_id=(student.session_device_id or str(payload.get('device_id') or '')).strip()[:64] or 'Kiosk',
            start_time=parsed_start,
            end_time=parsed_end,
            duration_seconds=duration_seconds,
            minutes_deducted=math.ceil(duration_seconds / 60) if duration_seconds > 0 else 0,
            call_status='Completed' if connected else 'No Answer',
        )
        local_start = timezone.localtime(record.start_time, tz)
        local_end = timezone.localtime(record.end_time, tz)
        return JsonResponse({
            "status": "saved",
            "student_code": student.code,
            "call": {
                "call_id": record.call_id,
                "parent_id": guardian.code if guardian else (parent_id or None),
                "date": local_start.strftime("%Y-%m-%d"),
                "time": local_start.strftime("%H:%M:%S"),
                "call_duration": record.duration_seconds,
                "call_connected": connected,
                "call_end": local_end.strftime("%H:%M:%S"),
            },
        }, status=201)

    if request.method != "GET":
        return JsonResponse({"error": "METHOD_NOT_ALLOWED", "message": "GET or POST required."}, status=405)

    try:
        limit = min(max(1, int(request.GET.get('limit') or 20)), 100)
    except (ValueError, TypeError):
        limit = 20

    phone_to_parent_id = {}
    for g in student.guardian_contacts.all():
        for p in (g.father_phone, g.mother_phone, g.emergency_phone):
            digits = "".join(filter(str.isdigit, str(p or "")))
            if digits and digits not in phone_to_parent_id:
                phone_to_parent_id[digits] = g.code

    records = CallRecord.objects.filter(student=student).select_related('guardian').order_by('-start_time')[:limit]

    history = []
    for r in records:
        local_start = timezone.localtime(r.start_time) if r.start_time else None
        local_end = timezone.localtime(r.end_time) if r.end_time else None
        clean_num = "".join(filter(str.isdigit, str(r.destination_number or "")))
        parent_id = r.guardian.code if r.guardian else phone_to_parent_id.get(clean_num)

        history.append({
            "call_id": r.call_id,
            "parent_id": parent_id,
            "date": local_start.strftime("%Y-%m-%d") if local_start else None,
            "time": local_start.strftime("%H:%M:%S") if local_start else None,
            "call_duration": r.duration_seconds or 0,
            "call_connected": bool(r.call_status == 'Completed' or (r.duration_seconds or 0) > 0),
            "call_end": local_end.strftime("%H:%M:%S") if local_end else None,
        })

    return JsonResponse({
        "student_code": student.code,
        "history": history
    })


def student_contacts(request, student_code):
    """Returns whitelisted guardian contacts for a student with parent_id and duration/validity left."""
    student = Student.objects.filter(
        Q(code=student_code) | Q(calling_code=student_code)
    ).select_related('school').first()
    if not student:
        return JsonResponse({"error": "STUDENT_NOT_FOUND", "message": f"Student '{student_code}' not found."}, status=404)

    if not _student_session_valid(request, student):
        return JsonResponse({"error": "SESSION_EXPIRED", "require_reauth": True, "redirect_to": "login"}, status=401)

    dur_limits = CallingDurationEngine.resolve_limits(student)
    daily_minutes_left = dur_limits['daily_remaining']
    expiry = validity_deadline(student)
    pay_per_minute = effective_billing_type(student) == 'pay_per_minute'
    validity_status = ('Not applicable' if pay_per_minute else
                       'Active' if expiry and expiry > timezone.now() else 'Expired')
    validity_days_left = (student.validity_expiry - timezone.localdate(
        timezone=CallingDurationEngine._school_tz(student)
    )).days if student.validity_expiry and not pay_per_minute else None
    validity_expiry = student.validity_expiry.isoformat() if student.validity_expiry else None

    active_guardians = list(student.guardian_contacts.filter(status='Active'))
    phone_to_parent_id = {}
    for g in active_guardians:
        for p in (g.father_phone, g.mother_phone, g.emergency_phone):
            digits = "".join(filter(str.isdigit, str(p or "")))
            if digits and digits not in phone_to_parent_id:
                phone_to_parent_id[digits] = g.code

    contacts = []
    seen = set()

    def add(name, phone, rel, parent_id=None):
        clean = "".join(filter(str.isdigit, str(phone or "")))
        if clean and clean not in seen:
            seen.add(clean)
            resolved_parent_id = parent_id or phone_to_parent_id.get(clean)
            contacts.append({
                "parent_id": resolved_parent_id,
                "name": name,
                "phone": phone,
                "relation": rel,
            })

    if student.primary_phone:
        add(student.guardian_name or "Primary Guardian", student.primary_phone, student.guardian_relation or "Guardian")
    if student.secondary_phone:
        add("Secondary Contact", student.secondary_phone, "Secondary Guardian")
    for g in active_guardians:
        if g.father_phone:
            add(g.name or g.relation or "Father", g.father_phone, g.relation or "Father", g.code)
        if g.mother_phone:
            add(g.name if g.relation == 'Mother' and g.name else "Mother", g.mother_phone, "Mother", g.code)
        if g.emergency_phone:
            add(f"{g.name or g.relation or 'Guardian'} (Emergency)", g.emergency_phone, "Emergency", g.code)

    return JsonResponse({
        "student_code": student.code,
        "daily_minutes_left": daily_minutes_left,
        "remaining_minutes": dur_limits["remaining_minutes"],
        "remaining_seconds": dur_limits["remaining_seconds"],
        "validity_status": validity_status,
        "validity_days_left": validity_days_left,
        "validity_expiry": validity_expiry,
        "contacts": contacts
    })


def student_whitelist_check(request, student_id):
    """Legacy/compatibility whitelist check endpoint."""
    phone = request.GET.get('phone', '')
    student = Student.objects.filter(Q(id=student_id) if student_id.isdigit() else Q(code=student_id)).first()
    if not student:
        return JsonResponse({"authorized": False, "message": "Student not found."}, status=404)

    if not _student_session_valid(request, student):
        return JsonResponse({"error": "SESSION_EXPIRED", "require_reauth": True, "redirect_to": "login"}, status=401)

    authorized, max_seconds, reason = CallAuthorizationEngine.authorize_call(student, phone)
    return JsonResponse({
        "student_id": student.id,
        "student_code": student.code,
        "phone": phone,
        "authorized": authorized,
        "max_duration_seconds": max_seconds,
        "message": reason
    })


@csrf_exempt
def call_authorize(request):
    """Validate active login session, frequency/plan limits, and authorize a single call."""
    if request.method != "POST":
        return JsonResponse({"error": "METHOD_NOT_ALLOWED", "message": "POST required."}, status=405)
    if not settings.CALL_GATEWAY_SECRET:
        return JsonResponse({"error": "CALL_CONTROLLER_UNAVAILABLE"}, status=503)

    data = _parse_request_data(request)
    device_id = str(data.get('device_id') or '').strip()
    device = _registered_device(request, device_id or None, body_token=data.get('device_token'))
    if not device:
        return JsonResponse({"authorized": False, "error": "INVALID_DEVICE_CREDENTIAL"}, status=401)
    try:
        result = CallSessionManager.initiate_session(
            str(data.get('student_code') or '').strip(),
            str(data.get('dialed_number') or data.get('phone') or '').strip(),
            device_id=device.device_id,
            session_token=_bearer(request) or str(data.get('session_token') or '').strip(),
        )
    except IntegrityError:
        return JsonResponse({"authorized": False, "error": "CALL_IN_PROGRESS"}, status=409)
    if result['authorized']:
        return JsonResponse(result)

    expired = result['reason'].startswith('Session expired')
    return JsonResponse({
        **result, "error": "SESSION_EXPIRED" if expired else "CALL_NOT_AUTHORIZED",
        "require_reauth": expired, "redirect_to": "login" if expired else None,
    }, status=401 if expired else 403)


def _gateway_event_ids(data):
    reference = data.get('gateway_reference')
    if not isinstance(reference, str) or not reference.strip() or len(reference) > 128:
        raise ValueError('A gateway reference is required.')
    return uuid.UUID(str(data.get('call_id'))), reference


@csrf_exempt
def call_prepare(request):
    """Claim an authorized call and return its destination before dialing."""
    from .models import CallingSession

    if request.method != 'POST':
        return JsonResponse({"error": "METHOD_NOT_ALLOWED"}, status=405)
    if not _signed_event(request, 'CALL_GATEWAY_SECRET'):
        return JsonResponse({"error": "INVALID_SIGNATURE"}, status=401)
    try:
        session = CallSessionManager.prepare(*_gateway_event_ids(_parse_request_data(request)))
    except (ValueError, CallingSession.DoesNotExist, IntegrityError):
        return JsonResponse({"error": "CALL_NOT_AVAILABLE"}, status=409)
    return JsonResponse({
        "call_id": str(session.call_id), "destination": session.destination,
        "max_seconds": session.allowed_seconds, "start_by": session.start_by.isoformat(),
        "policy_deadline": session.policy_deadline.isoformat(),
    })


@csrf_exempt
def call_connect(request):
    """Called by the trusted call controller when the destination answers."""
    from .models import CallingSession

    if request.method != 'POST':
        return JsonResponse({"error": "METHOD_NOT_ALLOWED"}, status=405)
    if not _signed_event(request, 'CALL_GATEWAY_SECRET'):
        return JsonResponse({"error": "INVALID_SIGNATURE"}, status=401)
    try:
        session, seconds = CallSessionManager.connect(*_gateway_event_ids(_parse_request_data(request)))
    except (ValueError, CallingSession.DoesNotExist) as exc:
        return JsonResponse({"error": "CALL_NOT_CONNECTABLE", "message": str(exc)}, status=409)
    return JsonResponse({
        "call_id": str(session.call_id), "max_seconds": seconds,
        "disconnect_at": session.disconnect_at.isoformat(), "destination": session.destination,
    })


@csrf_exempt
def call_reconcile(request):
    """Return overdue connected calls for reconciliation by the controller."""
    from .models import CallingSession

    if request.method != 'POST':
        return JsonResponse({"error": "METHOD_NOT_ALLOWED"}, status=405)
    if not _signed_event(request, 'CALL_GATEWAY_SECRET'):
        return JsonResponse({"error": "INVALID_SIGNATURE"}, status=401)
    now = timezone.now()
    overdue = CallingSession.objects.filter(
        ended_at__isnull=True, disconnect_at__lte=now,
    ).order_by('disconnect_at').values('call_id', 'gateway_reference', 'disconnect_at')[:100]
    return JsonResponse({"overdue": list(overdue)})


@csrf_exempt
def call_terminate(request):
    """Settle actual usage reported by the trusted call controller."""
    from .models import CallingSession

    if request.method != 'POST':
        return JsonResponse({"error": "METHOD_NOT_ALLOWED"}, status=405)
    if not _signed_event(request, 'CALL_GATEWAY_SECRET'):
        return JsonResponse({"error": "INVALID_SIGNATURE"}, status=401)
    data = _parse_request_data(request)
    seconds = data.get('duration_seconds')
    if type(seconds) is not int or seconds < 0:
        return JsonResponse({"error": "INVALID_DURATION"}, status=400)
    try:
        result = CallSessionManager.terminate_session(
            *_gateway_event_ids(data), seconds, data.get('termination_reason'),
        )
    except (ValueError, CallingSession.DoesNotExist) as exc:
        return JsonResponse({"error": "CALL_NOT_SETTLED", "message": str(exc)}, status=409)
    return JsonResponse(result)


def device_config(request, device_id):
    """Fetch device config, calling schedule, and duration settings."""
    if request.method != 'GET':
        return JsonResponse({"error": "METHOD_NOT_ALLOWED"}, status=405)
    device = _registered_device(request, device_id)
    if not device:
        return JsonResponse({"error": "INVALID_DEVICE_CREDENTIAL"}, status=401)
    student = device.assigned_student if device.assigned_student_id and device.assigned_student.school_id == device.school_id else None
    school = device.school

    limits = CallingDurationEngine.resolve_limits(student) if student else {
        "effective_per_call_limit": 15,
        "effective_daily_cap": 15
    }

    schedules = CallingScheduleRule.objects.filter(
        Q(school=school) | Q(school__isnull=True, franchise__isnull=True)
        | Q(school__isnull=True, franchise_id=school.franchise_id),
        is_active=True
    ).order_by('start_time')
    schedule_data = [
        {
            "name": s.name,
            "policy_type": s.policy_type,
            "start_time": s.start_time.strftime("%H:%M"),
            "end_time": s.end_time.strftime("%H:%M"),
            "days": s.days_of_week
        }
        for s in schedules
    ]

    warden = HostelWarden.objects.filter(school=school, status='On Duty').first()
    emergency_number = warden.phone if warden else (student.primary_phone if student else "+91 98101 23481")

    assigned_codes = list(device.assigned_students.filter(school=school).values_list('code', flat=True))
    if student and student.code not in assigned_codes:
        assigned_codes.append(student.code)

    return JsonResponse({
        "device_id": device.device_id,
        "name": device.name,
        "school": school.code,
        "manufacturer": device.manufacturer,
        "hardware_model": device.hardware_model,
        "os_version": device.os_version,
        "policy_profile": device.policy_profile,
        "kiosk_mode_locked": device.kiosk_mode_locked,
        "assignment_type": device.assignment_type,
        "allowed_gender": device.allowed_gender,
        "assigned_student": student.code if student else (assigned_codes[0] if len(assigned_codes) == 1 else None),
        "assigned_students": assigned_codes,
        "heartbeat_interval_sec": 60,
        "max_call_duration_min": limits.get("effective_per_call_limit", 15),
        "daily_cumulative_limit_min": limits.get("effective_daily_cap", 15),
        "calling_schedules": schedule_data,
        "emergency_number": emergency_number
    }, status=200)


def _bulk_student_fields(row):
    if not isinstance(row, dict):
        raise ValidationError('Expected a student record.')
    defaults = {
        'code': '', 'name': '', 'primary_phone': row.get('phone') or '',
        'guardian_name': 'Primary Guardian', 'guardian_relation': 'Father',
        'class_name': 'General', 'section': 'Section A', 'pin': '1234',
    }
    values = {}
    for key, default in defaults.items():
        value = row.get(key)
        if value is None or value == '':
            value = default
        max_length = Student._meta.get_field(key).max_length
        if not isinstance(value, str) or len(value.strip()) > max_length:
            raise ValidationError(f'{key} must be text with at most {max_length} characters.')
        values[key] = value.strip()
    if not values['code'] or not values['name']:
        raise ValidationError("Student 'code' and 'name' are required.")
    minutes = row.get('remaining_minutes')
    values['remaining_minutes'] = read_integer(120 if minutes in (None, '') else minutes, 'Remaining minutes')
    return values


def student_bulk_sync(request, school_code):
    """Import or update student and guardian list in bulk."""
    if request.method != "POST":
        return JsonResponse({"error": "METHOD_NOT_ALLOWED", "message": "POST required."}, status=405)

    if request.user.is_staff and not can_access_headquarters_module(request.user, 'schools', write=True):
        return JsonResponse({'error': 'FORBIDDEN'}, status=403)
    if not request.user.is_superuser and not request.user.is_staff:
        own_school = request.user.is_authenticated and SchoolAdminProfile.objects.filter(
            user=request.user, school__code=school_code, status='Active',
        ).exists()
        if not own_school:
            return JsonResponse({"error": "FORBIDDEN"}, status=403)

    school = School.objects.filter(code=school_code).first()
    if not school:
        return JsonResponse({"error": "SCHOOL_NOT_FOUND", "message": f"School '{school_code}' not found."}, status=404)

    data = _parse_request_data(request)
    students_data = data.get('students')
    if not isinstance(students_data, list):
        return JsonResponse({"error": "INVALID_PAYLOAD", "message": "'students' must be a list of student records."}, status=400)

    created_count = 0
    updated_count = 0
    errors = []

    with transaction.atomic():
        for idx, sdata in enumerate(students_data):
            try:
                fields = _bulk_student_fields(sdata)
            except ValidationError as exc:
                errors.append(f'Row {idx}: {exc.messages[0]}')
                continue

            code = fields['code']
            primary_phone = fields['primary_phone']
            guardian_name = fields['guardian_name']
            guardian_rel = fields['guardian_relation']
            pin = fields['pin']

            student = Student.objects.filter(code=code).first()
            if student and student.school_id != school.pk:
                errors.append(f"Row {idx}: Student code belongs to a different school.")
                continue
            if student:
                student.name = fields['name']
                student.class_name = fields['class_name']
                student.section = fields['section']
                if primary_phone:
                    student.primary_phone = primary_phone
                if guardian_name:
                    student.guardian_name = guardian_name
                if guardian_rel:
                    student.guardian_relation = guardian_rel
                if pin:
                    student.pin = pin
                student.save()
                updated_count += 1
            else:
                try:
                    fields['primary_phone'] = primary_phone or "+91 98000 00000"
                    student = create_student_with_code(
                        school=school,
                        status="Active",
                        validity_expiry=timezone.localdate() + timedelta(days=90),
                        **fields,
                    )
                except (CallingCodeUnavailable, SchoolCapacityReached) as exc:
                    errors.append(f"Row {idx}: {exc}")
                    continue
                except IntegrityError:
                    if not Student.objects.filter(code=code).exists():
                        raise
                    errors.append(f'Row {idx}: Student code was registered during this sync. Retry the row.')
                    continue
                created_count += 1

            if primary_phone:
                grd = Guardian.objects.filter(student=student).first()
                if not grd:
                    Guardian.objects.create(
                        school=school,
                        student=student,
                        code=f"GRD-{student.code}",
                        name=guardian_name,
                        relation=guardian_rel,
                        father_phone=primary_phone if guardian_rel == 'Father' else '',
                        mother_phone=primary_phone if guardian_rel == 'Mother' else '',
                        emergency_phone=primary_phone,
                        status='Active'
                    )

    return JsonResponse({
        "status": "success",
        "school_code": school.code,
        "total_processed": len(students_data),
        "created": created_count,
        "updated": updated_count,
        "errors": errors
    }, status=200)


@csrf_exempt
def payment_webhook(request):
    """Process recharge payment confirmation and credit student balance."""
    if request.method != "POST":
        return JsonResponse({"error": "METHOD_NOT_ALLOWED", "message": "POST required."}, status=405)

    if not _signed_event(request, 'PAYMENT_WEBHOOK_SECRET'):
        return JsonResponse({"error": "INVALID_SIGNATURE"}, status=401)
    data = _parse_request_data(request)
    if data.get('status') != 'successful':
        return JsonResponse({"status": "ignored"})

    reference = str(data.get('transaction_id') or '').strip()
    if not reference or len(reference) > 128 or data.get('amount') is None:
        return JsonResponse({"error": "PAYMENT_DETAILS_REQUIRED"}, status=400)
    student = Student.objects.filter(code=data.get('student_code')).first()
    plan = RechargePlan.objects.filter(code=data.get('plan_code')).first()
    if not student or not plan:
        return JsonResponse({"error": "STUDENT_OR_PLAN_NOT_FOUND"}, status=404)
    try:
        recharge = RechargeService.process_recharge(
            student, plan=plan, amount=data['amount'], payment_reference=reference,
            payment_mode='Verified Payment Webhook', voucher_ref=reference,
        )
    except (ValueError, IntegrityError) as exc:
        return JsonResponse({"error": "RECHARGE_REJECTED", "message": str(exc) if isinstance(exc, ValueError)
                             else "Payment reference already used."}, status=400)
    student.refresh_from_db()
    return JsonResponse({
        "status": "success", "recharge_id": recharge.recharge_id, "student_code": student.code,
        "plan_type": recharge.plan_type, "seconds_added": recharge.seconds_added,
        "minutes_added": recharge.minutes_added, "new_remaining_minutes": student.remaining_minutes,
        "wallet_balance": float(student.wallet_balance),
        "validity_expiry": student.validity_expiry.isoformat() if student.validity_expiry else None,
    })


def _payment_caller_authorized(request, student):
    """
    Allow either:
      1. Valid student kiosk Bearer session + X-Device-Token for this student, OR
      2. Authenticated portal user whose accessible_schools includes student.school.
    Returns (allowed: bool, status_code: int, error_code: str).
    """
    if _student_session_valid(request, student):
        return True, 200, ''
    user = getattr(request, 'user', None)
    if user and user.is_authenticated and user.is_active:
        if user.is_staff and not user.is_superuser and not can_access_headquarters_module(user, 'recharges', True):
            return False, 403, 'FORBIDDEN'
        if accessible_schools(user).filter(pk=student.school_id).exists():
            return True, 200, ''
        return False, 403, 'FORBIDDEN'
    return False, 401, 'UNAUTHORIZED'


def payment_plans_list(request):
    """List active recharge plans eligible for a student (for Android & web checkout)."""
    if request.method != 'GET':
        return JsonResponse({'error': 'METHOD_NOT_ALLOWED', 'message': 'GET required.'}, status=405)

    student_code = str(request.GET.get('student_code') or request.GET.get('student_id') or '').strip()
    if not student_code:
        return JsonResponse({'error': 'STUDENT_REQUIRED', 'message': 'student_code query parameter is required.'}, status=400)

    student = Student.objects.filter(
        Q(code=student_code) | Q(calling_code=student_code)
    ).select_related('school').first()
    if not student:
        return JsonResponse({'error': 'STUDENT_NOT_FOUND', 'message': f"Student '{student_code}' not found."}, status=404)

    allowed, status_code, error_code = _payment_caller_authorized(request, student)
    if not allowed:
        return JsonResponse({'error': error_code, 'message': 'Authentication required for this student.'}, status=status_code)

    school = student.school
    plan_type = str(request.GET.get('plan_type') or '').strip()
    plans_qs = RechargePlan.objects.filter(
        Q(school=school) | Q(school__isnull=True), status='Active',
    ).order_by('plan_type', 'price')
    if plan_type in ('validity', 'pay_per_minute'):
        plans_qs = plans_qs.filter(plan_type=plan_type)

    rate = float(school.rate_per_minute or 1)
    plans_data = [
        {
            'plan_code': p.code,
            'plan_type': p.plan_type,
            'name': p.name,
            'price': float(p.price),
            'currency': 'INR',
            'validity_days': p.validity_days,
            'minutes': round(float(p.price) / rate, 2) if p.plan_type == 'pay_per_minute' and rate > 0 else 0,
            'auto_cutoff_minutes': None if p.plan_type == 'pay_per_minute' else 5,
            'badge': p.badge_text or '',
        }
        for p in plans_qs
    ]
    return JsonResponse({
        'student_code': student.code,
        'school': school.code,
        'rate_per_minute': rate,
        'plans': plans_data,
    }, status=200)


@csrf_exempt
def payment_create_order(request):
    """Create a server-verified Razorpay / UPI order for a student recharge."""
    if request.method != 'POST':
        return JsonResponse({'error': 'METHOD_NOT_ALLOWED', 'message': 'POST required.'}, status=405)

    data = _parse_request_data(request)
    student_code = str(data.get('student_code') or data.get('student_id') or '').strip()
    if not student_code:
        return JsonResponse({'error': 'STUDENT_REQUIRED', 'message': 'student_code is required.'}, status=400)

    student = Student.objects.filter(
        Q(code=student_code) | Q(calling_code=student_code)
    ).select_related('school').first()
    if not student:
        return JsonResponse({'error': 'STUDENT_NOT_FOUND', 'message': f"Student '{student_code}' not found."}, status=404)

    allowed, status_code, error_code = _payment_caller_authorized(request, student)
    if not allowed:
        return JsonResponse({'error': error_code, 'message': 'Authentication required for this student.'}, status=status_code)

    if student.status != 'Active' or student.school.status != 'Active':
        return JsonResponse({'error': 'ACCOUNT_INACTIVE', 'message': 'Student or school account is inactive.'}, status=403)

    plan_code = str(data.get('plan_code') or '').strip()
    plan = None
    validity_days = None
    if plan_code:
        plan = RechargePlan.objects.filter(code=plan_code, status='Active').filter(
            Q(school=student.school) | Q(school__isnull=True)
        ).first()
        if not plan:
            return JsonResponse({'error': 'PLAN_NOT_FOUND', 'message': 'Selected recharge plan is unavailable.'}, status=404)
        plan_type = plan.plan_type
        plan_name = plan.name
        amount = plan.price
        validity_days = plan.validity_days if plan_type == 'validity' else None
    else:
        plan_type = str(data.get('plan_type') or 'pay_per_minute').strip()
        if plan_type != 'pay_per_minute':
            return JsonResponse({
                'error': 'PLAN_REQUIRED',
                'message': 'plan_code is required for validity-based online payments.',
            }, status=400)
        raw_amount = data.get('amount')
        try:
            amount = Decimal(str(raw_amount))
            if not amount.is_finite() or amount < Decimal('1.00') or amount > Decimal('99999.00') or amount != amount.quantize(Decimal('0.01')):
                raise ValueError
        except (InvalidOperation, ValueError, TypeError):
            return JsonResponse({
                'error': 'INVALID_AMOUNT',
                'message': 'Enter a valid amount between ₹1.00 and ₹99,999.00.',
            }, status=400)
        plan_name = f'Pay-Per-Minute Top-Up (₹{amount:.2f})'

    order_ref = f"ORD-{uuid.uuid4().hex[:16].upper()}"
    notes = {
        'order_ref': order_ref,
        'student_code': student.code,
        'school_code': student.school.code,
        'plan_type': plan_type,
        'plan_code': plan.code if plan else '',
    }
    try:
        rzp_order = create_razorpay_order(amount_inr=amount, receipt=order_ref, notes=notes)
    except PaymentGatewayError as exc:
        return JsonResponse({'error': exc.error_code, 'message': str(exc)}, status=exc.status_code)

    gateway_order_id = str(rzp_order.get('id') or '').strip()
    if not gateway_order_id:
        return JsonResponse({'error': 'GATEWAY_ERROR', 'message': 'Razorpay did not return an order id.'}, status=502)

    user = request.user if (getattr(request, 'user', None) and request.user.is_authenticated) else None
    payment_order = PaymentOrder.objects.create(
        order_ref=order_ref,
        gateway='razorpay',
        gateway_order_id=gateway_order_id,
        student=student,
        school=student.school,
        plan=plan,
        plan_type=plan_type,
        plan_name_cache=plan_name,
        amount=amount,
        currency=rzp_order.get('currency') or 'INR',
        validity_days=validity_days,
        status='Created',
        initiated_by=user,
    )

    return JsonResponse({
        'status': 'order_created',
        'gateway': 'razorpay',
        'key_id': settings.RAZORPAY_KEY_ID,
        'order_id': payment_order.gateway_order_id,
        'order_ref': payment_order.order_ref,
        'amount': float(payment_order.amount),
        'amount_paise': int(rzp_order.get('amount') or (payment_order.amount * 100)),
        'currency': payment_order.currency,
        'student_code': student.code,
        'student_name': student.name,
        'plan_type': payment_order.plan_type,
        'plan_name': payment_order.plan_name_cache,
        'prefill': {
            'name': student.guardian_name or student.name,
            'contact': student.primary_phone or '',
        },
    }, status=200)


@csrf_exempt
def payment_verify(request):
    """Verify Razorpay checkout signature and atomically credit the student."""
    if request.method != 'POST':
        return JsonResponse({'error': 'METHOD_NOT_ALLOWED', 'message': 'POST required.'}, status=405)

    data = _parse_request_data(request)
    order_id = str(data.get('razorpay_order_id') or data.get('order_id') or '').strip()
    payment_id = str(data.get('razorpay_payment_id') or data.get('payment_id') or '').strip()
    signature = str(data.get('razorpay_signature') or data.get('signature') or '').strip()
    if not (order_id and payment_id and signature):
        return JsonResponse({
            'error': 'PAYMENT_DETAILS_REQUIRED',
            'message': 'razorpay_order_id, razorpay_payment_id, and razorpay_signature are required.',
        }, status=400)

    payment_order = PaymentOrder.objects.filter(gateway_order_id=order_id).select_related('student', 'school', 'plan').first()
    if not payment_order:
        return JsonResponse({'error': 'ORDER_NOT_FOUND', 'message': 'Payment order not found.'}, status=404)

    allowed, status_code, error_code = _payment_caller_authorized(request, payment_order.student)
    if not allowed:
        return JsonResponse({'error': error_code, 'message': 'Authentication required for this order.'}, status=status_code)

    if not verify_checkout_signature(order_id=order_id, payment_id=payment_id, signature=signature):
        return JsonResponse({'error': 'INVALID_SIGNATURE', 'message': 'Payment signature verification failed.'}, status=401)

    try:
        order, recharge, already_processed = settle_payment_order(payment_order, payment_id)
    except (ValueError, IntegrityError) as exc:
        return JsonResponse({
            'error': 'SETTLEMENT_FAILED',
            'message': str(exc) if isinstance(exc, ValueError) else 'Payment reference already used.',
        }, status=400)

    student = order.student
    student.refresh_from_db()
    dur_limits = CallingDurationEngine.resolve_limits(student)
    return JsonResponse({
        'status': 'success',
        'already_processed': already_processed,
        'recharge_id': recharge.recharge_id,
        'order_id': order.gateway_order_id,
        'order_ref': order.order_ref,
        'payment_id': payment_id,
        'student_code': student.code,
        'plan_type': recharge.plan_type,
        'amount': float(order.amount),
        'seconds_added': recharge.seconds_added,
        'minutes_added': recharge.minutes_added,
        'validity_days_added': recharge.validity_days_added,
        'wallet_balance': float(student.wallet_balance),
        'remaining_minutes': dur_limits['remaining_minutes'],
        'remaining_seconds': dur_limits['remaining_seconds'],
        'validity_expiry': student.validity_expiry.isoformat() if student.validity_expiry else None,
    }, status=200)


@csrf_exempt
def razorpay_webhook(request):
    """Direct Razorpay server-to-server webhook for payment.captured / order.paid / payment.failed."""
    if request.method != 'POST':
        return JsonResponse({'error': 'METHOD_NOT_ALLOWED', 'message': 'POST required.'}, status=405)

    signature = request.headers.get('X-Razorpay-Signature', '').strip()
    if not verify_webhook_signature(raw_body=request.body, signature=signature):
        return JsonResponse({'error': 'INVALID_SIGNATURE', 'message': 'Invalid webhook signature.'}, status=401)

    try:
        payload = json.loads(request.body.decode('utf-8'))
    except (ValueError, UnicodeDecodeError):
        return JsonResponse({'error': 'INVALID_JSON'}, status=400)

    event = str(payload.get('event') or '').strip()
    payment_entity = (payload.get('payload') or {}).get('payment', {}).get('entity') or {}
    order_entity = (payload.get('payload') or {}).get('order', {}).get('entity') or {}

    order_id = str(payment_entity.get('order_id') or order_entity.get('id') or '').strip()
    payment_id = str(payment_entity.get('id') or '').strip()

    if not order_id:
        return JsonResponse({'status': 'ignored', 'reason': 'missing_order_id'}, status=200)

    payment_order = PaymentOrder.objects.filter(gateway_order_id=order_id).select_related('student', 'school', 'plan').first()
    if not payment_order:
        return JsonResponse({'status': 'ignored', 'reason': 'unknown_order'}, status=200)

    if event in ('payment.captured', 'order.paid'):
        if not payment_id:
            return JsonResponse({'status': 'ignored', 'reason': 'missing_payment_id'}, status=200)
        try:
            order, recharge, already_processed = settle_payment_order(payment_order, payment_id)
        except (ValueError, IntegrityError) as exc:
            return JsonResponse({'error': 'SETTLEMENT_FAILED', 'message': str(exc)}, status=400)
        return JsonResponse({
            'status': 'success',
            'already_processed': already_processed,
            'order_id': order.gateway_order_id,
            'recharge_id': recharge.recharge_id,
        }, status=200)

    if event == 'payment.failed':
        if payment_order.status == 'Created':
            reason = str(payment_entity.get('error_description') or payment_entity.get('error_reason') or 'Payment failed')[:255]
            payment_order.status = 'Failed'
            payment_order.failure_reason = reason
            payment_order.save(update_fields=['status', 'failure_reason'])
        return JsonResponse({'status': 'marked_failed', 'order_id': order_id}, status=200)

    return JsonResponse({'status': 'ignored', 'event': event}, status=200)


@csrf_exempt
def student_emergency_sos(request):
    """Dispatch emergency alert to on-duty warden and emergency contacts."""
    if request.method != "POST":
        return JsonResponse({"error": "METHOD_NOT_ALLOWED", "message": "POST required."}, status=405)

    data = _parse_request_data(request)
    student_code = (data.get('student_code') or '').strip()
    device_id = (data.get('device_id') or 'Kiosk Device').strip()
    location = (data.get('location') or 'Hostel Campus').strip()

    student = Student.objects.filter(code=student_code).select_related('school').first()
    if not student:
        return JsonResponse({"error": "STUDENT_NOT_FOUND", "message": f"Student '{student_code}' not found."}, status=404)

    if not _student_session_valid(request, student):
        return JsonResponse({"error": "SESSION_EXPIRED", "require_reauth": True, "redirect_to": "login"}, status=401)

    warden = HostelWarden.objects.filter(school=student.school, status='On Duty').first()
    school_emerg = student.school.primary_emergency_phone or student.school.warden_escalation_phone or "+91 98101 23481"
    warden_phone = warden.phone if warden else school_emerg
    warden_name = warden.name if warden else "Campus Security Desk"

    sos_id = f"SOS-{timezone.now().strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:4].upper()}"

    CallRecord.objects.create(
        call_id=sos_id,
        school=student.school,
        student=student,
        destination_number=warden_phone,
        call_type='Emergency',
        device_id=device_id,
        duration_seconds=0,
        minutes_deducted=0,
        call_status='Completed'
    )

    return JsonResponse({
        "status": "emergency_broadcast_active",
        "alert_id": sos_id,
        "student_code": student.code,
        "student_name": student.name,
        "location": location,
        "warden_contacted": {
            "name": warden_name,
            "phone": warden_phone,
            "hostel_block": warden.hostel_block if warden else student.hostel_wing
        },
        "campus_police_phone": school_emerg,
        "emergency_contacts": [
            {
                "name": student.guardian_name,
                "phone": student.primary_phone,
                "relation": student.guardian_relation
            }
        ]
    }, status=200)


def school_call_data(request, school_code):
    """Return call logs and summary statistics for a school."""
    if request.method != 'GET':
        return JsonResponse({"error": "METHOD_NOT_ALLOWED"}, status=405)
    if not request.user.is_authenticated:
        return JsonResponse({"error": "AUTHENTICATION_REQUIRED"}, status=401)
    if request.user.is_staff and not can_access_headquarters_module(request.user, 'call-history'):
        return JsonResponse({'error': 'FORBIDDEN'}, status=403)
    school = accessible_schools(request.user).filter(code=school_code).first()
    if not school:
        return JsonResponse({"error": "SCHOOL_NOT_FOUND"}, status=404)

    qs = CallRecord.objects.filter(school=school, student__school=school).select_related('student')

    student_code = request.GET.get('student_code')
    if student_code:
        qs = qs.filter(student__code=student_code)

    status_filter = request.GET.get('status')
    if status_filter:
        qs = qs.filter(call_status=status_filter)

    try:
        start_date = read_date(request.GET.get('start_date'), 'Start date')
        end_date = read_date(request.GET.get('end_date'), 'End date')
    except ValidationError as exc:
        return JsonResponse({'error': 'INVALID_DATE', 'message': exc.messages[0]}, status=400)
    if start_date and end_date and start_date > end_date:
        return JsonResponse({'error': 'INVALID_DATE_RANGE', 'message': 'Start date must be on or before end date.'}, status=400)

    if start_date:
        qs = qs.filter(start_time__date__gte=start_date)

    if end_date:
        qs = qs.filter(start_time__date__lte=end_date)

    total_calls = qs.count()
    total_minutes = qs.aggregate(Sum('minutes_deducted'))['minutes_deducted__sum'] or 0

    try:
        limit = min(max(int(request.GET.get('limit', 50)), 1), 200)
    except ValueError:
        limit = 50

    records = [
        {
            "call_id": r.call_id,
            "student_code": r.student.code,
            "student_name": r.student.name,
            "destination_number": r.destination_number,
            "call_type": r.call_type,
            "duration_seconds": r.duration_seconds,
            "minutes_deducted": r.minutes_deducted,
            "call_status": r.call_status,
            "start_time": r.start_time.isoformat()
        }
        for r in qs[:limit]
    ]

    return JsonResponse({
        "school_code": school.code,
        "total_calls": total_calls,
        "total_minutes": total_minutes,
        "records": records
    }, status=200)
