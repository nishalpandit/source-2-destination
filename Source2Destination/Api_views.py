"""
API views for student mobile app and kiosk devices.
"""
import os
import hashlib
import hmac
import json
import uuid
from datetime import timedelta
from django.conf import settings
from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.utils import timezone
from django.db import IntegrityError, transaction
from django.db.models import Q, Sum

from .models import (
    School, Student, Guardian, KioskDevice, DeviceAssignment, CallRecord,
    HostelWarden, RechargePlan, CallingScheduleRule, SchoolAdminProfile
)
from .calling_services import (
    CallingDurationEngine, CallingScheduleEngine, CallAuthorizationEngine, CallSessionManager,
    RechargeService, get_global_duration_rule, validity_deadline
)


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
    return bool(token and student.active_session_token
                and hmac.compare_digest(token, student.active_session_token)
                and student.session_started_at
                and student.session_started_at > timezone.now() - timedelta(minutes=15))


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
 

@csrf_exempt
def device_enroll(request):
    """Register kiosk hardware or update last seen timestamp."""
    if request.method != "POST":
        return JsonResponse({"error": "METHOD_NOT_ALLOWED", "message": "POST required for device enrollment."}, status=405)

    data = _parse_request_data(request)
    device_id = (data.get('device_id') or '').strip()
    if not device_id:
        return JsonResponse({"error": "MISSING_DEVICE_ID", "message": "Hardware device_id is required."}, status=400)

    school_code = (data.get('school_code') or '').strip()
    school = None
    if school_code:
        school = School.objects.filter(code__iexact=school_code).first()
        if not school:
            return JsonResponse({
                "error": "SCHOOL_NOT_FOUND",
                "message": f"Campus with code '{school_code}' not found. Please verify the school_code assigned to this device."
            }, status=404)
    else:
        # Fall back to single campus ONLY if exactly 1 school exists in the database
        if School.objects.count() == 1:
            school = School.objects.first()
        elif School.objects.count() == 0:
            school, _ = School.objects.get_or_create(
                code='SCH-1001',
                defaults={
                    "name": "Doon Valley Residential Academy",
                    "city": "Dehradun",
                    "admin_name": "Campus Administrator",
                    "admin_email": "admin@doonvalley.edu.in",
                    "status": "Active",
                }
            )
        else:
            return JsonResponse({
                "error": "MISSING_SCHOOL_CODE",
                "message": "Multiple campuses exist on this platform. Please provide 'school_code' in the enrollment payload to bind this device to your specific school."
            }, status=400)

    model_name = (data.get('model_name') or data.get('name') or "Android Kiosk Phone").strip()
    serial_number = (data.get('serial_number') or '').strip()
    imei = (data.get('imei') or '').strip()
    mac_address = (data.get('mac_address') or '').strip()
    raw_gender = (data.get('allowed_gender') or 'All').strip().lower()
    allowed_gender = 'Male' if raw_gender == 'male' else ('Female' if raw_gender == 'female' else 'All')

    device, created = KioskDevice.objects.get_or_create(
        device_id=device_id,
        defaults={
            "school": school,
            "name": model_name,
            "serial_number": serial_number,
            "imei": imei,
            "mac_address": mac_address,
            "kiosk_mode_locked": True,
            "status": "Online",
            "assignment_type": "Shared",
            "allowed_gender": allowed_gender,
            "last_heartbeat": timezone.now(),
        }
    )

    if not created:
        device.school = school
        device.name = model_name
        if serial_number:
            device.serial_number = serial_number
        if imei:
            device.imei = imei
        if mac_address:
            device.mac_address = mac_address
        if data.get('allowed_gender'):
            device.allowed_gender = allowed_gender
        device.status = "Online"
        device.last_heartbeat = timezone.now()
        device.save(update_fields=['school', 'name', 'serial_number', 'imei', 'mac_address', 'allowed_gender', 'status', 'last_heartbeat'])

    return JsonResponse({
        "status": "success",
        "device_id": device.device_id,
        "name": device.name,
        "allowed_gender": device.allowed_gender,
        "device": {
            "device_id": device.device_id,
            "name": device.name,
            "allowed_gender": device.allowed_gender,
        }
    }, status=201 if created else 200)


@csrf_exempt
def device_heartbeat(request):
    """Keep-alive ping from kiosk devices."""
    data = _parse_request_data(request)
    device_id = (data.get('device_id') or '').strip()

    if device_id:
        device = KioskDevice.objects.filter(device_id=device_id).first()
        if device:
            device.last_heartbeat = timezone.now()
            device.status = 'Online'
            device.save(update_fields=['last_heartbeat', 'status'])

    return JsonResponse({
        "status": "online"
    })


@csrf_exempt
@transaction.atomic
def student_auth(request):
    """Authenticate student by device and student code, returning limits and contacts."""
    if request.method != "POST":
        return JsonResponse({"error": "METHOD_NOT_ALLOWED", "message": "POST required for student authentication."}, status=405)

    data = _parse_request_data(request)
    device_id = (data.get('device_id') or '').strip()
    student_code = (data.get('student_code') or data.get('code') or '').strip()
    pin = str(data.get('pin') or '').strip()

    if not device_id:
        return JsonResponse({"error": "MISSING_DEVICE_ID", "message": "device_id is required."}, status=400)

    # check if device is registered
    device = KioskDevice.objects.filter(device_id=device_id).select_related('school', 'assigned_student').first()
    if not device:
        return JsonResponse({
            "error": "DEVICE_NOT_ENROLLED",
            "message": "This device is not enrolled in the campus system."
        }, status=404)

    # resolve student if device is assigned to a specific student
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

    # Enforce gender-by-service policy on the device
    device_gender = (device.allowed_gender or 'All').strip()
    student_gender = (student.gender or '').strip()
    if device_gender in ('Male', 'Female') and student_gender.lower() != device_gender.lower():
        return JsonResponse({
            "error": "GENDER_MISMATCH",
            "allowed_gender": device_gender,
            "student_gender": student_gender,
            "message": f"Access denied: This device is restricted to {device_gender} students only. {student_gender or 'Other'} students cannot log in on this device."
        }, status=403)

    # Enforce multi-student (or legacy single-student) whitelist if specific students were bound to this device
    assigned_ids = set(device.assigned_students.values_list('id', flat=True))
    if device.assigned_student_id:
        assigned_ids.add(device.assigned_student_id)
    if assigned_ids and student.id not in assigned_ids:
        return JsonResponse({
            "error": "HARDWARE_MISMATCH",
            "message": f"Student {student.name} ({student.code}) is not assigned to device {device.device_id}. Login rejected."
        }, status=403)

    student = Student.objects.select_for_update().select_related('school').get(pk=student.pk)
    if student.school_id != device.school_id or device.status == 'Maintenance':
        return JsonResponse({"error": "DEVICE_NOT_AVAILABLE"}, status=403)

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
    billing_type = getattr(school, 'billing_plan_type', 'validity') if school else 'validity'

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
    student.session_device_id = device_id
    student.save(update_fields=['code_last_used', 'active_session_token', 'session_started_at', 'session_device_id'])

    return JsonResponse({
        "status": "authenticated",
        "session_token": session_token,
        "auto_logout_after_call": True,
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
    prepaid = school.billing_plan_type == 'pay_per_minute'
    is_usable = dur_limits['remaining_seconds'] > 0 if prepaid else validity_active
    validity_status = 'Not applicable' if prepaid else ('Active' if validity_active else 'Expired')
    days_left = (student.validity_expiry - timezone.localdate(
        timezone=CallingDurationEngine._school_tz(student)
    )).days if student.validity_expiry and not prepaid else None
    calling_allowed = (
        is_usable and student.status == 'Active' and student.code_status == 'Active'
        and dur_limits['effective_call_seconds'] > 0
        and (school.calling_frequency_type != 'weekly' or dur_limits['weekly_calls_remaining'] > 0)
        and CallingScheduleEngine.is_call_allowed(student)[0]
    )

    plans = RechargePlan.objects.filter(
        Q(school=school) | Q(school__isnull=True), status='Active', plan_type=school.billing_plan_type,
    ).order_by('price')
    recharge_plans = [
        {
            "plan_code": p.code,
            "plan_type": p.plan_type,
            "name": p.name,
            "price": float(p.price),
            "validity_days": p.validity_days,
            "minutes": round(float(p.price / school.rate_per_minute), 2) if prepaid else 0,
            "auto_cutoff_minutes": None if prepaid else 5,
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

    if request.method != "GET":
        return JsonResponse({"error": "METHOD_NOT_ALLOWED", "message": "GET required."}, status=405)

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
    pay_per_minute = student.school.billing_plan_type == 'pay_per_minute'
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
    try:
        result = CallSessionManager.initiate_session(
            str(data.get('student_code') or '').strip(),
            str(data.get('dialed_number') or data.get('phone') or '').strip(),
            device_id=str(data.get('device_id') or '').strip(),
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
    device = KioskDevice.objects.filter(device_id=device_id).select_related('school', 'assigned_student').first()
    if not device:
        return JsonResponse({"error": "DEVICE_NOT_FOUND", "message": f"Device '{device_id}' not registered."}, status=404)

    student = device.assigned_student
    school = device.school

    limits = CallingDurationEngine.resolve_limits(student) if student else {
        "effective_per_call_limit": 15,
        "effective_daily_cap": 15
    }

    schedules = CallingScheduleRule.objects.filter(
        Q(school=school) | Q(school__isnull=True),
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

    assigned_codes = list(device.assigned_students.values_list('code', flat=True))
    if device.assigned_student and device.assigned_student.code not in assigned_codes:
        assigned_codes.append(device.assigned_student.code)

    return JsonResponse({
        "device_id": device.device_id,
        "name": device.name,
        "school": school.code,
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


def student_bulk_sync(request, school_code):
    """Import or update student and guardian list in bulk."""
    if request.method != "POST":
        return JsonResponse({"error": "METHOD_NOT_ALLOWED", "message": "POST required."}, status=405)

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
            code = (sdata.get('code') or '').strip()
            name = (sdata.get('name') or '').strip()
            if not code or not name:
                errors.append(f"Row {idx}: Missing student 'code' or 'name'.")
                continue

            primary_phone = (sdata.get('primary_phone') or sdata.get('phone') or '').strip()
            guardian_name = (sdata.get('guardian_name') or 'Primary Guardian').strip()
            guardian_rel = (sdata.get('guardian_relation') or 'Father').strip()
            class_name = (sdata.get('class_name') or 'General').strip()
            section = (sdata.get('section') or 'Section A').strip()
            pin = (sdata.get('pin') or '1234').strip()
            minutes = int(sdata.get('remaining_minutes') or 120)

            student = Student.objects.filter(code=code).first()
            if student and student.school_id != school.pk:
                errors.append(f"Row {idx}: Student code belongs to a different school.")
                continue
            if student:
                student.name = name
                student.class_name = class_name
                student.section = section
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
                student = Student.objects.create(
                    code=code,
                    calling_code=f"S2D-{school.code[:3]}-{code[-4:]}",
                    name=name,
                    school=school,
                    class_name=class_name,
                    section=section,
                    guardian_name=guardian_name,
                    guardian_relation=guardian_rel,
                    primary_phone=primary_phone or "+91 98000 00000",
                    pin=pin,
                    remaining_minutes=minutes,
                    status="Active",
                    validity_expiry=timezone.now().date() + timedelta(days=90)
                )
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
    school = School.objects.filter(code=school_code).first()
    if not school:
        return JsonResponse({"error": "SCHOOL_NOT_FOUND", "message": f"School '{school_code}' not found."}, status=404)

    qs = CallRecord.objects.filter(school=school).select_related('student')

    student_code = request.GET.get('student_code')
    if student_code:
        qs = qs.filter(student__code=student_code)

    status_filter = request.GET.get('status')
    if status_filter:
        qs = qs.filter(call_status=status_filter)

    start_date = request.GET.get('start_date')
    if start_date:
        qs = qs.filter(start_time__date__gte=start_date)

    end_date = request.GET.get('end_date')
    if end_date:
        qs = qs.filter(start_time__date__lte=end_date)

    total_calls = qs.count()
    total_minutes = qs.aggregate(Sum('minutes_deducted'))['minutes_deducted__sum'] or 0

    try:
        limit = min(int(request.GET.get('limit', 50)), 200)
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
