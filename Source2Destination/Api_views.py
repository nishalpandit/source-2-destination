"""
API views for student mobile app and kiosk devices.
"""
import os
import json
import uuid
from datetime import timedelta
from django.conf import settings
from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.utils import timezone
from django.db import transaction
from django.db.models import Q, Sum

from .models import (
    School, Student, Guardian, KioskDevice, DeviceAssignment, CallRecord,
    HostelWarden, RechargePlan, StudentRecharge, CallingScheduleRule
)
from .calling_services import (
    CallingDurationEngine, CallingScheduleEngine, CallAuthorizationEngine, CallSessionManager,
    ValidityService, get_global_duration_rule
)


def _parse_request_data(request):
    """Parse request body as JSON or fallback to POST/GET params."""
    if request.body:
        try:
            return json.loads(request.body.decode('utf-8'))
        except (ValueError, UnicodeDecodeError):
            pass
    return request.POST.dict() or request.GET.dict()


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
            "assignment_type": "Student",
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
        device.status = "Online"
        device.last_heartbeat = timezone.now()
        device.save(update_fields=['school', 'name', 'serial_number', 'imei', 'mac_address', 'status', 'last_heartbeat'])

    return JsonResponse({
        "status": "success",
        "device_id": device.device_id,
        "name": device.name,
        "device": {
            "device_id": device.device_id,
            "name": device.name,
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
    if not student_code and device.assignment_type == 'Student' and device.assigned_student:
        student_code = device.assigned_student.code

    if not student_code:
        return JsonResponse({"error": "MISSING_STUDENT_CODE", "message": "student_code is required."}, status=400)

    # verify device assignment
    if device.assignment_type == 'Student':
        if not device.assigned_student:
            return JsonResponse({
                "error": "DEVICE_NOT_ASSIGNED",
                "message": "This device has not been assigned to a student yet. Contact School Admin."
            }, status=403)

        if device.assigned_student.code != student_code and getattr(device.assigned_student, 'calling_code', None) != student_code:
            return JsonResponse({
                "error": "HARDWARE_MISMATCH",
                "message": f"This device is assigned exclusively to {device.assigned_student.name} ({device.assigned_student.code}). Login rejected."
            }, status=403)

        student = device.assigned_student
    else:
        # shared booth mode - match against school
        student = Student.objects.filter(
            Q(code=student_code) | Q(calling_code=student_code),
            school=device.school
        ).first()
        if not student:
            return JsonResponse({
                "error": "INVALID_STUDENT",
                "message": f"Student code {student_code} does not exist at {device.school.name}."
            }, status=401)

    # verify pin if student has one set
    if pin and student.pin and student.pin != pin:
        return JsonResponse({
            "error": "INVALID_PIN",
            "message": "Incorrect PIN."
        }, status=401)

    # verify account and validity
    if student.status != 'Active':
        return JsonResponse({
            "error": "ACCOUNT_INACTIVE",
            "message": f"Student account is currently {student.status}."
        }, status=403)

    school = student.school
    billing_type = getattr(school, 'billing_plan_type', 'validity') if school else 'validity'

    if billing_type == 'validity':
        if not ValidityService.evaluate(student)["is_usable"]:
            return JsonResponse({
                "error": "VALIDITY_EXPIRED",
                "message": "Validity-Based Plan has expired. Recharge required."
            }, status=403)
    else:
        if (student.remaining_minutes or 0) <= 0:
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

    session_token = f"SESS-{uuid.uuid4().hex[:14].upper()}"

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
    student.save(update_fields=['code_last_used', 'active_session_token', 'session_started_at'])

    return JsonResponse({
        "status": "authenticated",
        "session_token": session_token,
        "auto_logout_after_call": True,
        "student": {
            "code": student.code,
            "name": student.name,
            "remaining_minutes": student.remaining_minutes,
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
        "max_call_seconds": dur_limits.get("effective_per_call_limit", 5) * 60,
        "contacts": contacts,
    })


def student_profile(request, student_code):
    """Fetch student quota, minutes balance, and calling status."""
    student = Student.objects.filter(
        Q(code=student_code) | Q(calling_code=student_code)
    ).select_related('school').first()
    if not student:
        return JsonResponse({"error": "STUDENT_NOT_FOUND", "message": "Student not found."}, status=404)

    dur_limits = CallingDurationEngine.resolve_limits(student)
    allowed_in_sched, sched_reason, window_type = CallingScheduleEngine.is_call_allowed(student)

    today_usage = CallingDurationEngine.minutes_used_today(student)

    return JsonResponse({
        "status": "success",
        "student": {
            "code": student.code,
            "name": student.name,
            "remaining_minutes": student.remaining_minutes,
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

    eval_res = ValidityService.evaluate(student)
    validity_status = eval_res.get("status", "Active")
    days_left = eval_res.get("days_left", 0)
    is_usable = eval_res.get("is_usable", True)

    calling_allowed = bool(
        is_usable and
        student.status == 'Active' and
        student.code_status == 'Active' and
        student.remaining_minutes > 0
    )

    recharge_required = bool(
        validity_status in ["Expiring", "Grace Period", "Expired"] or
        student.remaining_minutes <= 10
    )

    plans = RechargePlan.objects.filter(
        Q(school=student.school) | Q(school__isnull=True),
        status='Active'
    ).order_by('plan_type', 'price')[:6]
    recharge_plans = [
        {
            "plan_code": p.code,
            "plan_type": p.plan_type,
            "name": p.name,
            "price": float(p.price),
            "validity_days": p.validity_days,
            "minutes": p.minutes_allocated,
            "auto_cutoff_minutes": p.per_call_cap,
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
        "remaining_minutes": student.remaining_minutes,
        "wallet_balance": float(student.wallet_balance or 0),
        "recharge_required": recharge_required,
        "recharge_plans": recharge_plans
    }, status=200)


def student_schedule_verification(request, student_code):
    """Check if the student is currently allowed to make calls based on active schedule."""
    student = Student.objects.filter(
        Q(code=student_code) | Q(calling_code=student_code)
    ).select_related('school').first()
    if not student:
        return JsonResponse({"error": "STUDENT_NOT_FOUND", "message": "Student not found."}, status=404)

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

    if request.method == "POST":
        from datetime import datetime, timedelta
        data = _parse_request_data(request)

        call_id = (data.get('call_id') or '').strip() or f"CAL-{timezone.now().strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:4].upper()}"
        parent_id = (data.get('parent_id') or '').strip()
        date_str = (data.get('date') or '').strip()
        time_str = (data.get('time') or '').strip()
        call_end_str = (data.get('call_end') or '').strip()
        try:
            call_duration = max(0, int(data.get('call_duration') or 0))
        except (ValueError, TypeError):
            call_duration = 0

        raw_connected = data.get('call_connected')
        if isinstance(raw_connected, str):
            call_connected = raw_connected.strip().lower() in ('true', '1', 'yes')
        elif raw_connected is None:
            call_connected = call_duration > 0
        else:
            call_connected = bool(raw_connected)

        guardian = None
        if parent_id:
            guardian = student.guardian_contacts.filter(code=parent_id).first()

        destination_number = (
            (guardian.father_phone or guardian.mother_phone or guardian.emergency_phone) if guardian else None
        ) or student.primary_phone or ""

        def parse_dt(d_str, t_str):
            if not d_str and not t_str:
                return None
            base_date = d_str or timezone.localdate().strftime("%Y-%m-%d")
            base_time = t_str or "00:00:00"
            for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
                try:
                    naive = datetime.strptime(f"{base_date} {base_time}", fmt)
                    return timezone.make_aware(naive, timezone.get_current_timezone())
                except ValueError:
                    continue
            return None

        start_time = parse_dt(date_str, time_str) or timezone.now()
        end_time = None
        if call_end_str:
            if "T" in call_end_str or "-" in call_end_str:
                try:
                    end_time = datetime.fromisoformat(call_end_str)
                    if timezone.is_naive(end_time):
                        end_time = timezone.make_aware(end_time, timezone.get_current_timezone())
                except ValueError:
                    end_time = None
            else:
                end_time = parse_dt(date_str or timezone.localtime(start_time).strftime("%Y-%m-%d"), call_end_str)
        if end_time is None and call_duration > 0:
            end_time = start_time + timedelta(seconds=call_duration)

        call_type = guardian.relation if (guardian and guardian.relation in ('Father', 'Mother', 'Guardian', 'Emergency')) else 'Father'
        call_status = (data.get('status') or '').strip() or ('Completed' if call_connected else 'No Answer')
        minutes_used = ((call_duration + 59) // 60) if (call_connected and call_duration > 0) else 0
        billing_type = getattr(student.school, 'billing_plan_type', 'validity') if student.school else 'validity'
        rate = float(getattr(student.school, 'rate_per_minute', 1) or 1) if student.school else 1.0

        rec, created = CallRecord.objects.update_or_create(
            call_id=call_id,
            defaults={
                'school': student.school,
                'student': student,
                'guardian': guardian,
                'destination_number': destination_number,
                'call_type': call_type,
                'start_time': start_time,
                'end_time': end_time,
                'duration_seconds': call_duration,
                'minutes_deducted': minutes_used,
                'call_status': call_status,
            }
        )

        # Under Pay-Per-Minute Plan deduct minutes & wallet balance; always auto-logout student after call
        from decimal import Decimal
        if created and billing_type == 'pay_per_minute' and minutes_used > 0:
            student.remaining_minutes = max(0, student.remaining_minutes - minutes_used)
            student.wallet_balance = max(Decimal('0.00'), (student.wallet_balance or Decimal('0.00')) - (Decimal(str(rate)) * Decimal(minutes_used)))
        student.active_session_token = None
        student.session_started_at = None
        student.save(update_fields=['remaining_minutes', 'wallet_balance', 'active_session_token', 'session_started_at'])

        local_start = timezone.localtime(rec.start_time) if rec.start_time else None
        local_end = timezone.localtime(rec.end_time) if rec.end_time else None
        return JsonResponse({
            "status": "saved",
            "student_code": student.code,
            "remaining_minutes": student.remaining_minutes,
            "wallet_balance": float(student.wallet_balance or 0),
            "session_expired": True,
            "require_reauth": True,
            "redirect_to": "login",
            "call": {
                "call_id": rec.call_id,
                "parent_id": rec.guardian.code if rec.guardian else (parent_id or None),
                "date": local_start.strftime("%Y-%m-%d") if local_start else None,
                "time": local_start.strftime("%H:%M:%S") if local_start else None,
                "call_duration": rec.duration_seconds,
                "call_connected": bool(rec.call_status == 'Completed' or rec.duration_seconds > 0),
                "call_end": local_end.strftime("%H:%M:%S") if local_end else None,
            }
        }, status=201 if created else 200)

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

    dur_limits = CallingDurationEngine.resolve_limits(student)
    today_usage = CallingDurationEngine.minutes_used_today(student)
    daily_cap = dur_limits.get("effective_daily_cap", student.daily_limit_min or 15)
    daily_minutes_left = max(0, daily_cap - today_usage)
    max_call_minutes = dur_limits.get("hard_max_call_duration", 15)

    eval_res = ValidityService.evaluate(student)
    validity_status = eval_res.get("status", "Active")
    validity_days_left = eval_res.get("days_left", 0)
    validity_expiry = student.validity_expiry.strftime("%Y-%m-%d") if student.validity_expiry else None
    is_usable = eval_res.get("is_usable", True)
    duration_left_minutes = min(student.remaining_minutes, daily_minutes_left) if is_usable else 0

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
        "remaining_minutes": student.remaining_minutes,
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

    data = _parse_request_data(request)
    student_code = (data.get('student_code') or '').strip()
    dialed_number = (data.get('dialed_number') or data.get('phone') or '').strip()
    device_id = (data.get('device_id') or 'Kiosk Booth').strip()
    session_token = (data.get('session_token') or '').strip()
    if not session_token:
        auth_header = request.META.get('HTTP_AUTHORIZATION', '')
        if auth_header.lower().startswith('bearer '):
            session_token = auth_header[7:].strip()

    result = CallSessionManager.initiate_session(
        student_code,
        dialed_number,
        device_id=device_id,
        session_token=session_token,
        enforce_session=True,
    )
    if result.get('authorized'):
        return JsonResponse({
            "authorized": True,
            "session_token": result.get("session_token"),
            "max_seconds": result.get("max_allowed_seconds", 0),
            "recipient_name": result.get("recipient_name", ""),
            "billing_plan_type": result.get("billing_plan_type"),
            "calling_frequency_type": result.get("calling_frequency_type"),
        }, status=200)
    else:
        reason = result.get("reason", "Call not authorized.")
        is_session_err = "Session expired" in reason
        return JsonResponse({
            "authorized": False,
            "error": "SESSION_EXPIRED" if is_session_err else "CALL_NOT_AUTHORIZED",
            "require_reauth": is_session_err,
            "redirect_to": "login" if is_session_err else None,
            "reason": reason,
        }, status=401 if is_session_err else 403)


@csrf_exempt
def call_terminate(request):
    """Record call end, deduct usage per plan, and auto-expire student session (auto logout)."""
    if request.method != "POST":
        return JsonResponse({"error": "METHOD_NOT_ALLOWED", "message": "POST required."}, status=405)

    data = _parse_request_data(request)
    student_code = (data.get('student_code') or '').strip()
    dialed_number = (data.get('dialed_number') or '').strip()
    duration_seconds = int(data.get('duration_seconds') or 0)
    termination_reason = data.get('termination_reason') or 'Completed'
    device_id = data.get('device_id') or 'Kiosk Booth'

    result = CallSessionManager.terminate_session(
        student_code,
        dialed_number,
        duration_seconds=duration_seconds,
        termination_reason=termination_reason,
        device_id=device_id
    )
    if not result.get("success"):
        return JsonResponse({
            "status": "error",
            "message": result.get("error", "Call termination failed.")
        }, status=400)

    return JsonResponse({
        "status": "success",
        "call_id": result.get("call_id"),
        "minutes_deducted": result.get("minutes_deducted", 0),
        "amount_deducted": result.get("amount_deducted", 0.0),
        "remaining_minutes": result.get("remaining_minutes", 0),
        "wallet_balance": result.get("wallet_balance", 0.0),
        "session_expired": True,
        "require_reauth": True,
        "redirect_to": "login",
    }, status=200)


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

    return JsonResponse({
        "device_id": device.device_id,
        "name": device.name,
        "school": school.code,
        "kiosk_mode_locked": device.kiosk_mode_locked,
        "assignment_type": device.assignment_type,
        "assigned_student": student.code if student else None,
        "heartbeat_interval_sec": 60,
        "max_call_duration_min": limits.get("effective_per_call_limit", 15),
        "daily_cumulative_limit_min": limits.get("effective_daily_cap", 15),
        "calling_schedules": schedule_data,
        "emergency_number": emergency_number
    }, status=200)


@csrf_exempt
def student_bulk_sync(request, school_code):
    """Import or update student and guardian list in bulk."""
    if request.method != "POST":
        return JsonResponse({"error": "METHOD_NOT_ALLOWED", "message": "POST required."}, status=405)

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
            if student:
                student.name = name
                student.school = school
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

    data = _parse_request_data(request)
    student_code = (data.get('student_code') or '').strip()
    plan_code = (data.get('plan_code') or '').strip()
    recharge_id = (data.get('recharge_id') or data.get('transaction_id') or f"RCG-PG-{uuid.uuid4().hex[:8].upper()}").strip()
    amount = float(data.get('amount') or 0.0)

    student = Student.objects.filter(code=student_code).select_related('school').first()
    if not student:
        return JsonResponse({"error": "STUDENT_NOT_FOUND", "message": f"Student '{student_code}' not found."}, status=404)

    plan = RechargePlan.objects.filter(code=plan_code).first() if plan_code else None
    plan_type = data.get('plan_type') or (plan.plan_type if plan else getattr(student.school, 'billing_plan_type', 'validity'))
    days_override = data.get('validity_days_added')
    recharge = RechargeService.process_recharge(
        student=student,
        plan=plan,
        amount=amount if amount else None,
        validity_days=int(days_override) if days_override is not None else None,
        plan_type=plan_type,
        payment_mode=data.get("payment_mode") or "Payment Gateway Webhook",
        voucher_ref=recharge_id,
    )

    return JsonResponse({
        "status": "success",
        "recharge_id": recharge.recharge_id,
        "student_code": student.code,
        "plan_type": recharge.plan_type,
        "minutes_added": recharge.minutes_added,
        "new_remaining_minutes": student.remaining_minutes,
        "wallet_balance": float(student.wallet_balance or 0),
        "validity_expiry": student.validity_expiry.strftime("%Y-%m-%d") if student.validity_expiry else None
    }, status=200)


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