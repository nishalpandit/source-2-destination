"""
Super Admin Environment Views
Source 2 Destination — Global Governance Portal
Handles all Super Admin UI views, dynamic school management, and institutional KPI metrics.
"""
import os
import csv
import json
import uuid
from calendar import monthrange
from django import forms
from django.contrib import messages
from datetime import timedelta
from ipaddress import ip_address
from django.shortcuts import render, redirect, get_object_or_404
from django.http import HttpResponse, Http404, HttpResponseBadRequest, JsonResponse
from django.template.loader import get_template
from django.template import TemplateDoesNotExist
from django.utils import timezone
from django.contrib.auth.models import Group, Permission, User
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Sum, Count, Q, Avg, Min, Max
from .models import (
    School, Franchise, Student, GlobalDurationRule, CampusDurationRule,
    CallingScheduleRule, GlobalValidityRule, RechargePlan, StudentRecharge,
    ValidityExtensionLog, KioskDevice, DeviceAssignment, HostelWarden, CallRecord,
    SchoolAdminProfile, CampusSubscription, FinancialTransaction, SystemAuditLog,
    PlatformSetting, FranchiseRechargeRequest
)
from .calling_services import (
    get_global_duration_rule, get_global_validity_rule,
    CallingDurationEngine, CallingScheduleEngine, ValidityService, RechargeService
)


from .validity_actions import extend_student_validity
from .recharge_requests import decide_request
from .plan_forms import RechargePlanForm, SchoolCallingPolicyForm
from .device_access import device_enabled, issue_enrollment_token, revoke_device_credentials
from .input_validation import invalid_form, read_decimal, read_integer
from .access import scoped_record
from .portal_credentials import save_school_admin_login, validate_portal_password
from .headquarters_permissions import HEADQUARTERS_MODULES


def log_admin_action(request, action_type, domain, target_id, description):
    try:
        ip = request.META.get('REMOTE_ADDR')
        ip = str(ip_address(ip)) if ip else None
    except ValueError:
        ip = None
    SystemAuditLog.objects.create(
        actor=request.user.get_username()[:128],
        actor_role='SUPER_ADMIN' if request.user.is_superuser else 'HQ_STAFF',
        action_type=action_type,
        target_domain=domain,
        target_id=str(target_id)[:64],
        description=description,
        ip_address=ip,
    )


def dashboard(request):
    """Render Super Admin Primary Dashboard with live system metrics."""
    if not request.user.is_superuser:
        return render(request, 'super-admin/settings/roles.html', {'staff_landing': True})
    total_campuses = School.objects.count()
    active_campuses = School.objects.filter(status='Active').count()
    active_school_percent = round((active_campuses / total_campuses * 100), 1) if total_campuses > 0 else 0.0

    total_students = Student.objects.count()
    active_students = Student.objects.filter(status='Active').count()

    franchises_count = Franchise.objects.filter(status='Active').count()
    today_date = timezone.localdate()
    total_calls = CallRecord.objects.count()
    calls_today = CallRecord.objects.filter(start_time__date=today_date).count()
    active_kiosks = KioskDevice.objects.filter(status='Online').count()
    total_kiosks = KioskDevice.objects.count()

    settled_payments = FinancialTransaction.objects.filter(status='Successful')
    total_revenue_val = settled_payments.aggregate(total=Sum('amount'))['total'] or 0
    total_revenue = f"{total_revenue_val:,.2f}"

    recent_schools = School.objects.select_related('franchise').order_by('-id')[:5]
    recent_recharges = StudentRecharge.objects.select_related('student', 'school', 'plan').order_by('-created_at')[:5]

    # Dynamic Dashboard Charts
    plan_counts = {}
    for s in School.objects.all():
        if s.subscription_status == 'Suspended':
            label = 'Suspended'
        else:
            label = (s.subscription_plan or 'Standard').strip()
        plan_counts[label] = plan_counts.get(label, 0) + 1
    sub_plans = list(plan_counts.keys())
    sub_counts = list(plan_counts.values())
    has_sub_data = any(c > 0 for c in sub_counts)

    month_cats = []
    sub_rev_monthly = []
    rech_rev_monthly = []
    has_rev_data = False
    now = today_date
    for i in range(11, -1, -1):
        year, offset = divmod(now.year * 12 + now.month - 1 - i, 12)
        month = offset + 1
        month_cats.append(now.replace(year=year, month=month, day=1).strftime('%b'))
        totals = settled_payments.filter(created_at__year=year, created_at__month=month).aggregate(
            recharges=Sum('amount', filter=Q(category='Student Recharge'), default=0),
            other=Sum('amount', filter=~Q(category='Student Recharge'), default=0),
        )
        s_rev, r_rev = totals['other'], totals['recharges']
        sub_rev_monthly.append(float(s_rev))
        rech_rev_monthly.append(float(r_rev))
        if s_rev > 0 or r_rev > 0:
            has_rev_data = True

    sa_charts = {
        "revenueTrend": {
            "categories": month_cats if has_rev_data else [],
            "subscriptions": sub_rev_monthly if has_rev_data else [],
            "recharges": rech_rev_monthly if has_rev_data else []
        },
        "subscriptions": {
            "categories": sub_plans if has_sub_data else [],
            "data": sub_counts if has_sub_data else []
        }
    }

    context = {
        "total_campuses": total_campuses,
        "active_campuses": active_campuses,
        "active_school_percent": active_school_percent,
        "total_students": total_students,
        "active_students": active_students,
        "franchises_count": franchises_count,
        "total_calls": total_calls,
        "calls_today": calls_today,
        "active_kiosks": active_kiosks,
        "total_kiosks": total_kiosks,
        "total_revenue": total_revenue,
        "recent_schools": recent_schools,
        "recent_recharges": recent_recharges,
        "sa_charts_json": json.dumps(sa_charts),
    }
    return render(request, 'super-admin/dashboard.html', context)


def schools_list(request):
    """
    Super Admin: Dynamic School Directory & Management
    Computes real-time campus statistics and provides server-side data bindings.
    """
    total_campuses = School.objects.count()
    active_campuses = School.objects.filter(status='Active').count()
    suspended_campuses = School.objects.filter(status='Suspended').count()
    total_enrolled = Student.objects.count()
    avg_per_campus = int(total_enrolled / total_campuses) if total_campuses > 0 else 0
    expiring_subs = School.objects.filter(subscription_status='Expiring').count()
    franchise_assigned_count = School.objects.filter(franchise__isnull=False).count()
    franchise_assigned_percent = f"{round((franchise_assigned_count / total_campuses * 100), 1)}%" if total_campuses > 0 else "0%"
    franchises = list(Franchise.objects.filter(status='Active').values('code', 'name'))
    schools_qs = School.objects.select_related('franchise').order_by('-id')

    schools_data = [
        {
            "id": s.code,
            "code": s.code,
            "name": s.name,
            "city": s.city,
            "franchise": s.franchise.name if s.franchise else s.franchise_name_cache or "Unassigned",
            "adminName": s.admin_name,
            "adminEmail": s.admin_email,
            "students": s.students.count(),
            "studentSeats": s.student_seats,
            "activeStudents": s.students.filter(status="Active").count(),
            "subscriptionPlan": s.subscription_plan,
            "subscriptionStatus": s.subscription_status,
            "status": s.status
        }
        for s in schools_qs
    ]

    context = {
        "schools": schools_qs,
        "schools_json": json.dumps(schools_data),
        "total_campuses": total_campuses,
        "active_campuses": active_campuses,
        "suspended_campuses": suspended_campuses,
        "total_enrolled": f"{total_enrolled:,}",
        "avg_per_campus": avg_per_campus,
        "expiring_subs": expiring_subs,
        "franchise_assigned_percent": franchise_assigned_percent,
        "franchises": franchises,
        "franchise_count": len(franchises)
    }
    return render(request, 'super-admin/schools/list.html', context)


@transaction.atomic
def school_add(request):
    """Super Admin: Provision and register a new campus tenant."""
    if request.method == "POST":
        name = request.POST.get('name', '').strip()
        code = request.POST.get('code', '').strip()
        city = request.POST.get('city', '').strip()

        if not name or not city:
            return HttpResponseBadRequest("Name and City are required fields.")

        # Ensure unique code
        if not code:
            code = f"SCH-{School.objects.count() + 1001}"
        elif School.objects.filter(code=code).exists():
            code = f"{code}-{School.objects.count() + 1}"

        franchise_id = request.POST.get('franchise_id')
        franchise = Franchise.objects.filter(Q(code=franchise_id) | Q(id=franchise_id if str(franchise_id).isdigit() else 0)).first()

        try:
            seats = read_integer(request.POST.get('student_seats') or 550, 'Student seats', 1)
            daily_cap = read_integer(request.POST.get('daily_duration_cap') or 15, 'Daily duration cap', 1)
            hostel_blocks_count = read_integer(request.POST.get('hostel_blocks_count') or 4, 'Hostel blocks')
        except ValidationError as exc:
            return invalid_form(exc)
        status = "Active" if 'activate_immediately' not in request.POST or request.POST.get('activate_immediately') else "Suspended"
        admin_username = request.POST.get('username', '').strip() or f"admin_{code.lower().replace('-', '_')}"
        admin_password = request.POST.get('password', '')
        admin_email = request.POST.get('admin_email', '').strip() or f"admin@{code.lower()}.edu"
        admin_name = request.POST.get('admin_name', 'Campus Administrator').strip()
        if User.objects.filter(username__iexact=admin_username).exists():
            return HttpResponseBadRequest('That username is already assigned. Choose a new username.')
        admin_user = User(username=admin_username, email=admin_email, first_name=admin_name[:150])
        try:
            validate_portal_password(admin_password, admin_user)
        except ValidationError as exc:
            return invalid_form(exc)

        school = School.objects.create(
            code=code,
            name=name,
            campus_type=request.POST.get('campus_type', 'Co-ed Residential Boarding'),
            affiliation_board=request.POST.get('affiliation_board', 'CBSE'),
            website=request.POST.get('website', ''),
            city=city,
            state=request.POST.get('state', 'Uttarakhand'),
            postal_code=request.POST.get('postal_code', ''),
            country=request.POST.get('country', 'India'),
            address=request.POST.get('address', ''),
            timezone=request.POST.get('timezone', 'Asia/Kolkata'),
            hostel_blocks_count=hostel_blocks_count,
            franchise=franchise,
            franchise_name_cache=franchise.name if franchise else '',
            admin_name=request.POST.get('admin_name', 'Campus Administrator'),
            admin_email=request.POST.get('admin_email', 'admin@institution.edu'),
            admin_phone=request.POST.get('admin_phone', ''),
            secondary_contact_name=request.POST.get('secondary_contact_name', ''),
            secondary_contact_email=request.POST.get('secondary_contact_email', ''),
            secondary_contact_phone=request.POST.get('secondary_contact_phone', ''),
            subscription_plan=request.POST.get('subscription_plan', 'Campus Growth Annual'),
            billing_cycle=request.POST.get('billing_cycle', 'Annually'),
            student_seats=seats,
            enrolled_students=0,
            active_students=0,
            daily_duration_cap=daily_cap,
            calling_window_start=request.POST.get('calling_window_start', '17:00'),
            calling_window_end=request.POST.get('calling_window_end', '19:30'),
            allowed_calling_days=request.POST.get('allowed_calling_days', 'All 7 Days'),
            emergency_calling_allowed=True,
            status=status,
            subscription_status="Active"
        )

        admin_user.set_password(admin_password)
        admin_user.save()
        SchoolAdminProfile.objects.create(
            user=admin_user,
            school=school, admin_id=f'ADM-{school.code}', name=admin_name, email=admin_email,
            phone=request.POST.get('admin_phone', ''), designation='Campus Principal / Administrator', status='Active',
        )
        log_admin_action(request, 'CREATE', 'School', school.code, f'Created school {school.name} and its administrator.')
        return redirect('source2destination:super_admin_schools_list')

    # GET request
    franchises = Franchise.objects.filter(status='Active').order_by('name')
    context = {
        "franchises": franchises,
    }
    return render(request, 'super-admin/schools/add.html', context)


@transaction.atomic
def school_edit(request, school_id=None):
    """Super Admin: Edit campus profile and configuration."""
    target_id = school_id or request.GET.get('id')
    if not target_id:
        return redirect('/super-admin/schools/list.html')

    school = School.objects.filter(Q(code=target_id) | Q(id=target_id if str(target_id).isdigit() else 0)).first()
    if not school:
        return redirect('/super-admin/schools/list.html')

    if request.method == "POST" and school:
        # School details
        school.name = request.POST.get('name', school.name).strip()
        school.campus_type = request.POST.get('campus_type', school.campus_type)
        school.affiliation_board = request.POST.get('affiliation_board', school.affiliation_board)
        school.website = request.POST.get('website', school.website).strip()
        school.city = request.POST.get('city', school.city).strip()
        school.state = request.POST.get('state', school.state).strip()
        school.postal_code = request.POST.get('postal_code', school.postal_code).strip()
        school.country = request.POST.get('country', school.country).strip()
        if request.POST.get('hostel_blocks_count'):
            try:
                school.hostel_blocks_count = int(request.POST['hostel_blocks_count'])
            except ValueError:
                pass
        school.timezone = request.POST.get('timezone', school.timezone)
        school.address = request.POST.get('address', school.address).strip()

        # Franchise & principal
        franchise_id = (request.POST.get('franchise_id') or request.POST.get('franchise') or '').strip()
        if franchise_id:
            new_franchise = Franchise.objects.filter(
                Q(code=franchise_id) | Q(name=franchise_id) | Q(id=franchise_id if str(franchise_id).isdigit() else 0)
            ).first()
            if new_franchise:
                school.franchise = new_franchise
                school.franchise_name_cache = new_franchise.name
        elif 'franchise_id' in request.POST or 'franchise' in request.POST:
            school.franchise = None
            school.franchise_name_cache = "Direct Institutional"

        school.admin_name = (request.POST.get('admin_name') or request.POST.get('adminName', school.admin_name)).strip()
        school.admin_email = (request.POST.get('admin_email') or request.POST.get('adminEmail', school.admin_email)).strip()
        school.admin_phone = (request.POST.get('admin_phone') or request.POST.get('phone', school.admin_phone)).strip()
        school.secondary_contact_name = request.POST.get('secondary_contact_name', school.secondary_contact_name).strip()
        school.secondary_contact_email = request.POST.get('secondary_contact_email', school.secondary_contact_email).strip()
        school.secondary_contact_phone = request.POST.get('secondary_contact_phone', school.secondary_contact_phone).strip()

        # Subscription & calling caps
        school.subscription_plan = request.POST.get('subscription_plan', school.subscription_plan)
        school.billing_cycle = request.POST.get('billing_cycle', school.billing_cycle)
        if request.POST.get('student_seats'):
            try:
                school.student_seats = int(request.POST['student_seats'])
            except ValueError:
                pass
        if request.POST.get('daily_duration_cap'):
            try:
                school.daily_duration_cap = int(request.POST['daily_duration_cap'])
            except ValueError:
                pass
        if request.POST.get('calling_window_start'):
            school.calling_window_start = request.POST['calling_window_start']
        if request.POST.get('calling_window_end'):
            school.calling_window_end = request.POST['calling_window_end']
        if request.POST.get('allowed_calling_days'):
            school.allowed_calling_days = request.POST['allowed_calling_days']
        if request.POST.get('kiosk_group_tag'):
            school.kiosk_group_tag = request.POST['kiosk_group_tag']
        school.emergency_calling_allowed = request.POST.get('emergency_calling_allowed') == 'on' or request.POST.get('emergency_calling_allowed') is True

        # Caller ID & emergency numbers
        if request.POST.get('primary_emergency_phone'):
            school.primary_emergency_phone = request.POST['primary_emergency_phone'].strip()
        if request.POST.get('secondary_emergency_phone'):
            school.secondary_emergency_phone = request.POST['secondary_emergency_phone'].strip()
        if request.POST.get('warden_escalation_phone'):
            school.warden_escalation_phone = request.POST['warden_escalation_phone'].strip()
        if 'display_school_caller_id' in request.POST:
            school.display_school_caller_id = request.POST.get('display_school_caller_id') in ['on', 'true', True]
        if 'show_guardian_whitelist_numbers' in request.POST:
            school.show_guardian_whitelist_numbers = request.POST.get('show_guardian_whitelist_numbers') in ['on', 'true', True]
        if 'notify_sms_guardians' in request.POST:
            school.notify_sms_guardians = request.POST.get('notify_sms_guardians') in ['on', 'true', True]

        if 'status' in request.POST:
            school.status = request.POST.get('status')
            if school.status == 'Suspended':
                school.active_students = 0
            else:
                school.active_students = school.enrolled_students

        school_pwd = request.POST.get('school_admin_password', '')
        school_uname = request.POST.get('school_admin_username', '').strip()
        if school_pwd or school_uname:
            profile = SchoolAdminProfile.objects.filter(school=school).select_related('user').first()
            user = profile.user if profile else None
            try:
                user = save_school_admin_login(user, school_uname or (user.username if user else school.code.lower()),
                                               school_pwd, school.admin_email)
            except ValidationError as exc:
                return invalid_form(exc)
            if profile:
                if profile.user_id != user.pk:
                    profile.user = user
                    profile.save(update_fields=['user'])
            else:
                SchoolAdminProfile.objects.create(
                    user=user, school=school, admin_id=f'ADM-{school.code}',
                    name=school.admin_name, email=school.admin_email, phone=school.admin_phone,
                    designation='Principal / School Administrator', status='Active',
                )

        school.save()
        log_admin_action(request, 'UPDATE', 'School', school.code, f'Updated school {school.name}.')
        return redirect(f"/super-admin/schools/details.html?id={school.code}")

    franchises = Franchise.objects.filter(status='Active').order_by('name')
    school_admin_profile = SchoolAdminProfile.objects.filter(school=school).select_related('user').first()
    context = {
        "school": school,
        "franchises": franchises,
        "school_admin_profile": school_admin_profile
    }
    return render(request, 'super-admin/schools/edit.html', context)


def school_details(request, school_id=None):
    """Super Admin: 360-degree School dossier & management view."""
    target_id = school_id or request.GET.get('id')
    if not target_id:
        return redirect('/super-admin/schools/list.html')

    school = School.objects.filter(Q(code=target_id) | Q(id=target_id if str(target_id).isdigit() else 0)).select_related('franchise').first()
    if not school:
        return redirect('/super-admin/schools/list.html')

    students = Student.objects.filter(school=school).select_related('school').order_by('-pk')
    calls = CallRecord.objects.filter(school=school)
    context = {
        'school': school, 'students': students,
        'student_count': students.count(), 'active_student_count': students.filter(status='Active').count(),
        'administrators': SchoolAdminProfile.objects.filter(school=school),
        'devices': KioskDevice.objects.filter(school=school),
        'subscriptions': CampusSubscription.objects.filter(school=school),
        'school_transactions': FinancialTransaction.objects.filter(school=school).order_by('-created_at')[:100],
        'call_count': calls.count(),
        'calling_minutes': round((calls.aggregate(total=Sum('duration_seconds'))['total'] or 0) / 60, 1),
        'recent_calls': calls.select_related('student').order_by('-start_time')[:50],
    }
    return render(request, 'super-admin/schools/details.html', context)


@transaction.atomic
def calling_duration(request):
    """Super Admin: View & edit platform-wide calling duration ceilings."""
    rule = get_global_duration_rule()

    schools = School.objects.order_by('name')
    school_id = request.POST.get('school') if request.method == 'POST' else request.GET.get('school')
    policy_school = get_object_or_404(schools, pk=school_id) if school_id and school_id.isdecimal() else None
    policy_post = request.method == 'POST' and request.POST.get('action') == 'save_school_policy'
    if policy_post and not policy_school:
        raise Http404('Select a school.')
    policy_form = SchoolCallingPolicyForm(
        request.POST if policy_post else None, instance=policy_school, ceiling=rule.hard_max_call_duration,
    ) if policy_school else None
    if policy_post and policy_form.is_valid():
        policy_form.save()
        log_admin_action(request, 'POLICY_OVERRIDE', 'Calling Policy', policy_school.code,
                         f'Updated the calling and billing policy for {policy_school.name}.')
        messages.success(request, 'School calling policy saved.')
        return redirect(f'{request.path}?school={policy_school.pk}')

    if request.method == "POST" and not policy_post:
        fields = (
            ('default_call', 'default_call_duration', 'Default call duration', 3, 30),
            ('max_call', 'hard_max_call_duration', 'Hard call duration limit', 5, 60),
            ('max_daily', 'max_daily_student_cap', 'Daily cap', 5, 90),
            ('max_weekly', 'max_weekly_student_cap', 'Weekly cap', 15, 300),
            ('warn_sec', 'low_balance_warn_sec', 'Low balance warning threshold', 15, 180),
        )
        try:
            for key, attribute, label, minimum, maximum in fields:
                if key in request.POST:
                    setattr(rule, attribute, read_integer(request.POST[key], label, minimum, maximum))
        except ValidationError as exc:
            return invalid_form(exc)
        rule.save()
        log_admin_action(request, 'POLICY_OVERRIDE', 'Calling Duration', 'global', 'Updated platform call limits.')
        return redirect('/super-admin/calling-duration/index.html')

    context = {
        "rule": rule, "policy_schools": schools, "policy_school": policy_school, "policy_form": policy_form,
    }
    return render(request, 'super-admin/calling-duration/index.html', context)


@transaction.atomic
def calling_schedules(request):
    """Manage persisted global baselines and individual school overrides."""
    from django.shortcuts import get_object_or_404
    from django.contrib import messages
    from .schedule_forms import ScheduleRuleForm, schedule_context
    schools = School.objects.all().order_by('name')
    school_id = request.GET.get('school') or request.POST.get('school')
    school = get_object_or_404(School, pk=school_id) if school_id else None
    rules = CallingScheduleRule.objects.filter(school=school) if school else CallingScheduleRule.objects.filter(school__isnull=True, franchise__isnull=True)
    instance = get_object_or_404(rules, pk=request.POST.get('rule_id')) if request.method == 'POST' and request.POST.get('rule_id') else None
    form = None
    if request.method == 'POST':
        if request.POST.get('action') == 'delete' and instance:
            rule_id, rule_name = instance.pk, instance.name
            instance.delete()
            log_admin_action(request, 'DELETE', 'Calling Schedule', rule_id, f'Deleted calling window {rule_name}.')
            messages.success(request, 'Calling window deleted.')
            return redirect(request.get_full_path())
        form = ScheduleRuleForm(request.POST, instance=instance)
        if form.is_valid():
            rule = form.save(commit=False)
            rule.school = school
            rule.save()
            log_admin_action(request, 'UPDATE' if instance else 'CREATE', 'Calling Schedule', rule.pk,
                             f'Saved calling window {rule.name} for {school.name if school else "all schools"}.')
            messages.success(request, 'Calling schedule saved and published.')
            return redirect(request.get_full_path())
    context = {'schools': schools, 'school': school, **schedule_context(school, form)}
    return render(request, 'super-admin/calling-schedules/index.html', context)


@transaction.atomic
def validity_rules(request):
    """Super Admin: Global student validity and expiration rules."""
    rule = get_global_validity_rule()

    if request.method == "POST":
        try:
            if 'grace_hours' in request.POST:
                rule.grace_period_hours = read_integer(request.POST['grace_hours'], 'Grace period (hours)', 0, 168)
        except ValidationError as exc:
            return invalid_form(exc)
        rule.reminder_days = request.POST.get('reminder_days', rule.reminder_days)
        rule.preserve_unused_minutes = ('preserve_unused' in request.POST) or (request.POST.get('preserve_unused_minutes') == 'on')
        rule.auto_suspend_on_expiry = ('auto_suspend' in request.POST) or (request.POST.get('auto_suspend_on_expiry') == 'on')
        rule.save()
        log_admin_action(request, 'POLICY_OVERRIDE', 'Validity Rules', 'global', 'Updated student validity rules.')
        return redirect('/super-admin/validity/rules.html')

    context = {
        "rule": rule,
    }
    return render(request, 'super-admin/validity/rules.html', context)


@transaction.atomic
def validity_extend_student(request):
    response = extend_student_validity(request, Student.objects.all())
    if response.status_code == 200:
        result = json.loads(response.content)
        log_admin_action(request, 'UPDATE', 'Student Validity', result['student_code'],
                         f'Extended validity through {result["new_expiry"]}.')
    return response


@transaction.atomic
def validity_overview(request):
    """Super Admin: Monitor student calling accounts validity & bulk extension."""
    if request.method == "POST":
        try:
            days = read_integer(request.POST.get('days', 90), 'Extension duration (days)', 7, 365)
        except ValidationError as exc:
            return invalid_form(exc)
        school = get_object_or_404(School, code=request.POST.get('school'))
        reason = request.POST.get('reason', '').strip() or 'Administrative term extension'
        if len(reason) > 255:
            return HttpResponseBadRequest('The extension reason can contain up to 255 characters.')
        try:
            count = ValidityService.bulk_extend(school, days, reason)
        except OverflowError:
            return HttpResponseBadRequest('The extension would exceed the valid date range.')
        log_admin_action(request, 'UPDATE', 'School Validity', school.code,
                         f'Extended validity by {days} days for {count} student accounts.')
        return redirect('/super-admin/validity/overview.html')

    students_qs = Student.objects.select_related('school').order_by('-id')
    schools = School.objects.all().order_by('name')

    # Compute KPI statistics dynamically
    valid_active = 0
    expiring_soon = 0
    grace_period = 0
    expired = 0

    students_data = []
    for s in students_qs:
        v_info = ValidityService.evaluate(s)
        status = v_info["status"]
        if status == "Active":
            valid_active += 1
        elif status == "Expiring":
            expiring_soon += 1
        elif status == "Grace Period":
            grace_period += 1
        else:
            expired += 1

        students_data.append({
            "id": s.code,
            "name": s.name,
            "studentCode": s.calling_code,
            "school": s.school.name,
            "validityStart": s.validity_start.strftime("%Y-%m-%d") if s.validity_start else "-",
            "validityExpiry": s.validity_expiry.strftime("%Y-%m-%d") if s.validity_expiry else "-",
            "remainingMinutes": s.remaining_minutes,
            "validityStatus": status,
            "status": s.status,
        })

    context = {
        "schools": schools,
        "students": students_qs,
        "students_json": json.dumps(students_data),
        "total_count": students_qs.count(),
        "valid_active": valid_active,
        "expiring_soon": expiring_soon,
        "grace_period": grace_period,
        "expired": expired,
    }
    return render(request, 'super-admin/validity/overview.html', context)


@transaction.atomic
def recharges_overview(request):
    """Super Admin: Dual Calling & Recharge Plans catalog and direct student allocation."""
    if request.method == "POST":
        action = request.POST.get('action', 'allocate')
        if action in ('approve_franchise_credit', 'reject_franchise_credit'):
            decision = 'Approved' if action == 'approve_franchise_credit' else 'Rejected'
            try:
                item = decide_request(request_id=uuid.UUID(request.POST.get('request_id', '')),
                                      decision=decision, actor=request.user)
            except FranchiseRechargeRequest.DoesNotExist:
                raise Http404('Credit request not found.') from None
            except ValueError as exc:
                messages.error(request, str(exc))
            else:
                messages.success(request, f'Recharge request status: {item.status}.')
                log_admin_action(request, 'UPDATE', 'Franchise Credit', str(item.request_id),
                                 f'Recharge request status: {item.status}.')
            return redirect(request.path)
        if action == 'disable_plan':
            plan = get_object_or_404(RechargePlan, code=request.POST.get('plan_code'))
            plan.status = 'Draft'
            plan.save(update_fields=['status'])
            log_admin_action(request, 'UPDATE', 'Recharge Plan', plan.code, 'Disabled calling plan.')
            messages.success(request, 'Plan disabled.')
            return redirect(request.path)
        if action != 'allocate':
            return HttpResponseBadRequest('Select a recharge action.')

        plan_code = (request.POST.get('plan') or '').strip()
        target_code = (request.POST.get('target_code') or '').strip()
        plan = get_object_or_404(RechargePlan, code=plan_code) if plan_code else None
        student = Student.objects.filter(Q(code=target_code) | Q(calling_code=target_code)).first() if target_code else None
        try:
            if not student:
                raise ValueError('Select a student.')
            plan_type = plan.plan_type if plan else request.POST.get('plan_type') or student.school.billing_plan_type
            complimentary = plan_type == 'validity'
            recharge = RechargeService.process_recharge(
                student, plan=plan, amount=None if plan or complimentary else request.POST.get('amount'),
                validity_days=request.POST.get('validity_days'),
                plan_type=plan_type,
                payment_mode='Super Admin Direct Allocation',
                complimentary=complimentary,
            )
        except ValueError as exc:
            messages.error(request, str(exc))
        else:
            change = f'{recharge.validity_days_added} days of validity' if complimentary else f'{recharge.seconds_added} seconds of calling credit'
            log_admin_action(request, 'CREATE', 'Recharge Allocation', recharge.recharge_id,
                             f'Allocated {change} to {student.code}.')
            messages.success(request, 'Validity extended without collecting payment.' if complimentary else 'Calling credit applied.')
        return redirect(request.path)

    plans = RechargePlan.objects.select_related('school').all().order_by('plan_type', 'price')
    schools = School.objects.all().order_by('name')

    context = {
        "plans": plans,
        "schools": schools,
        "pending_franchise_credits": FranchiseRechargeRequest.objects.filter(status='Pending')
            .select_related('student', 'school', 'franchise', 'plan').order_by('created_at')[:50],
    }
    return render(request, 'super-admin/recharges/overview.html', context)


@transaction.atomic
def recharge_create_plan(request):
    """Super Admin: Create or edit Validity-Based or Pay-Per-Minute calling & recharge plan."""
    plan_code = request.GET.get('plan')
    plan = get_object_or_404(RechargePlan, code=plan_code) if plan_code else None
    form = RechargePlanForm(request.POST if request.method == 'POST' else None, instance=plan)
    if request.method == 'POST' and form.is_valid():
        item = form.save(commit=False)
        if not item.pk:
            item.code = f'PLAN-{uuid.uuid4().hex[:16].upper()}'
        validity = item.plan_type == 'validity'
        item.validity_days = item.validity_days if validity else 0
        item.per_call_cap = 5 if validity else 0
        item.minutes_allocated = int(item.price / item.school.rate_per_minute) if (
            not validity and item.school and item.school.rate_per_minute > 0
        ) else 0
        item.badge_text = '5-MIN CUT-OFF' if validity else 'PAY-PER-MINUTE'
        item.save()
        log_admin_action(request, 'UPDATE' if plan else 'CREATE', 'Recharge Plan', item.code, f'Saved calling plan {item.name}.')
        return redirect('/super-admin/recharges/overview.html')

    return render(request, 'super-admin/recharges/create-plan.html', {'form': form, 'plan': plan})


def recharge_history(request):
    """Super Admin: Global recharge ledger."""
    recharges_qs = StudentRecharge.objects.select_related('student', 'school', 'plan', 'financial_transaction').order_by('-created_at')

    recharges_data = [
        {
            "id": r.recharge_id,
            "date": r.created_at.strftime("%Y-%m-%d %H:%M"),
            "studentName": r.student.name,
            "studentCode": r.student.calling_code,
            "school": r.school.name,
            "planName": r.plan_name_cache,
            "minutesAdded": r.minutes_added,
            "secondsAdded": r.seconds_added,
            "validityDays": r.validity_days_added,
            "amount": float(r.amount) if r.plan_type != 'validity' or r.payment_reference else None,
            "status": 'Applied' if r.status == 'Successful' and not r.payment_reference else r.status,
            "paymentStatus": 'Verified' if r.payment_reference and hasattr(r, 'financial_transaction') else 'No verified payment',
            "paymentMode": r.payment_mode,
            "voucherRef": r.voucher_ref,
        }
        for r in recharges_qs
    ]

    context = {
        "recharges": recharges_qs,
        "recharges_json": json.dumps(recharges_data),
    }
    return render(request, 'super-admin/recharges/history.html', context)


# --- Franchise Partners ---

def franchises_list(request):
    """
    Super Admin: Fleet-wide Regional Franchise Partners Directory & Overview.
    """
    franchises_qs = Franchise.objects.all().order_by('name')
    total_franchises = franchises_qs.count()
    active_franchises = franchises_qs.filter(status='Active').count()
    total_schools = School.objects.filter(franchise__isnull=False).count()
    avg_comm = franchises_qs.aggregate(avg=Avg('commission_rate'))['avg']
    avg_commission = f"{avg_comm:.1f}%" if avg_comm is not None else "0.0%"
    min_comm = franchises_qs.aggregate(min=Min('commission_rate'))['min']
    max_comm = franchises_qs.aggregate(max=Max('commission_rate'))['max']
    commission_range = f"{min_comm:.1f}% – {max_comm:.1f}%" if min_comm is not None else "0.0%" 

    franchises_data = []
    for f in franchises_qs:
        assigned_schools_count = f.schools.count()
        enrolled_students_count = Student.objects.filter(school__franchise=f).count()
        franchises_data.append({
            "id": f.code,
            "pk": f.id,
            "name": f.name,
            "code": f.code,
            "partnerContact": f.partner_contact,
            "email": f.email,
            "phone": f.phone,
            "territory": f.territory,
            "commissionRate": float(f.commission_rate),
            "assignedSchools": assigned_schools_count,
            "enrolledStudents": enrolled_students_count,
            "status": f.status,
            "createdDate": f.created_at.strftime("%Y-%m-%d") if f.created_at else "2026-01-01"
        })

    context = {
        "franchises": franchises_qs,
        "franchises_json": json.dumps(franchises_data),
        "total_franchises": total_franchises,
        "active_franchises": active_franchises,
        "total_schools": total_schools,
        "avg_commission": avg_commission,
        "commission_range": commission_range,
    }
    return render(request, 'super-admin/franchises/list.html', context)


@transaction.atomic
def franchise_add(request):
    """
    Super Admin: Onboard a new Regional Franchise Partner & Territory License.
    """
    if request.method == 'POST':
        name = request.POST.get('name', '').strip()
        code = request.POST.get('code', '').strip().upper()
        partner_contact = request.POST.get('partner_contact', '').strip()
        email = request.POST.get('email', '').strip()
        phone = request.POST.get('phone', '').strip()
        territory = request.POST.get('territory', '').strip()
        try:
            commission_rate = read_decimal(
                request.POST.get('commission_rate', '15.00'), 'Commission rate', max_digits=5, maximum=100,
            )
        except ValidationError as exc:
            return invalid_form(exc)
        status = request.POST.get('status', 'Active')

        if not code:
            code = f"FRN-{Franchise.objects.count() + 101}"

        franchise_username = request.POST.get('username', '').strip()
        franchise_password = request.POST.get('password', '')
        if not franchise_username:
            franchise_username = f"franchise_{code.lower().replace('-', '_')}"

        if User.objects.filter(username__iexact=franchise_username).exists():
            return HttpResponseBadRequest('That username is already assigned. Choose a new username.')
        if Franchise.objects.filter(code=code).exists():
            return HttpResponseBadRequest('That franchise code is already assigned.')
        franchise_user = User(username=franchise_username, email=email, first_name=(partner_contact or name)[:150])
        try:
            validate_portal_password(franchise_password, franchise_user)
        except ValidationError as exc:
            return invalid_form(exc)

        try:
            with transaction.atomic():
                franchise_user.set_password(franchise_password)
                franchise_user.save()
                franchise = Franchise.objects.create(
                    code=code, name=name, partner_contact=partner_contact, email=email,
                    phone=phone, territory=territory, commission_rate=commission_rate,
                    status='Active' if status.lower() == 'active' else 'Suspended', user=franchise_user,
                )
        except IntegrityError:
            return HttpResponseBadRequest('The franchise or login could not be created. Check the code and username.')

        log_admin_action(
            request,
            action_type="CREATE",
            domain="Franchise",
            target_id=franchise.code,
            description=f"Onboarded regional franchise partner: {name} ({code}) covering {territory}"
        )
        return redirect('/super-admin/franchises/list.html')

    return render(request, 'super-admin/franchises/add.html')


@transaction.atomic
def franchise_edit(request):
    """
    Super Admin: Edit Franchise Partner details, territory boundary & commission %.
    """
    target_id = request.GET.get('id', '') or request.POST.get('id', '')
    if not target_id:
        return redirect('/super-admin/franchises/list.html')

    franchise = Franchise.objects.filter(Q(code=target_id) | Q(pk=target_id if target_id.isdigit() else 0)).first()
    if not franchise:
        return redirect('/super-admin/franchises/list.html')

    if request.method == 'POST' and franchise:
        franchise.name = request.POST.get('name', franchise.name).strip()
        franchise.partner_contact = request.POST.get('partner_contact', franchise.partner_contact).strip()
        franchise.email = request.POST.get('email', franchise.email).strip()
        franchise.phone = request.POST.get('phone', franchise.phone).strip()
        franchise.territory = request.POST.get('territory', franchise.territory).strip()

        comm_val = request.POST.get('commission_rate', '')
        if comm_val:
            try:
                franchise.commission_rate = float(comm_val)
            except ValueError:
                pass

        status = request.POST.get('status', franchise.status)
        franchise.status = 'Active' if status in ['Active', 'active'] else 'Suspended'
        franchise.save()

        log_admin_action(
            request,
            action_type="UPDATE",
            domain="Franchise",
            target_id=franchise.code,
            description=f"Updated franchise profile & commission rate for {franchise.name}"
        )
        return redirect('/super-admin/franchises/list.html')

    franchise_dict = {
        "id": franchise.code if franchise else "FRN-101",
        "name": franchise.name if franchise else "North India EduNet Partners",
        "partnerContact": franchise.partner_contact if franchise else "Vikramaditya Singhania",
        "email": franchise.email if franchise else "v.singhania@northedunet.in",
        "phone": franchise.phone if franchise else "+91 98101 22334",
        "territory": franchise.territory if franchise else "North India Boarding Corridor",
        "commissionRate": float(franchise.commission_rate) if franchise else 18.00,
        "status": franchise.status if franchise else "Active"
    }

    context = {
        "franchise": franchise,
        "franchise_json": json.dumps(franchise_dict),
    }
    return render(request, 'super-admin/franchises/edit.html', context)


def franchise_details(request):
    """
    Super Admin: Franchise 360° Territory Performance, Schools & Commission Ledger.
    """
    target_id = request.GET.get('id', '')
    if not target_id:
        return redirect('/super-admin/franchises/list.html')

    franchise = Franchise.objects.filter(Q(code=target_id) | Q(pk=target_id if target_id.isdigit() else 0)).first()
    if not franchise:
        return redirect('/super-admin/franchises/list.html')

    assigned_schools = franchise.schools.all().order_by('name') if franchise else []
    total_students = Student.objects.filter(school__franchise=franchise).count() if franchise else 0
    recent_transactions = FinancialTransaction.objects.filter(franchise=franchise).order_by('-created_at')[:20] if franchise else []

    franchise_dict = {
        "id": franchise.code if franchise else "FRN-101",
        "name": franchise.name if franchise else "North India EduNet Partners",
        "partnerContact": franchise.partner_contact if franchise else "Vikramaditya Singhania",
        "email": franchise.email if franchise else "v.singhania@northedunet.in",
        "phone": franchise.phone if franchise else "+91 98101 22334",
        "territory": franchise.territory if franchise else "North India Boarding Corridor",
        "commissionRate": float(franchise.commission_rate) if franchise else 18.00,
        "status": franchise.status if franchise else "Active",
        "schoolsCount": len(assigned_schools),
        "studentsCount": total_students
    }

    context = {
        "franchise": franchise,
        "franchise_json": json.dumps(franchise_dict),
        "assigned_schools": assigned_schools,
        "total_students": total_students,
        "recent_transactions": recent_transactions,
    }
    return render(request, 'super-admin/franchises/details.html', context)


# --- School Administrators ---

def school_admins_list(request):
    """
    Super Admin: Campus Administrator Fleet Directory & Telemetry.
    """
    admins_qs = SchoolAdminProfile.objects.select_related('school', 'user').order_by('-id')
    total_admins = admins_qs.count()
    active_admins = admins_qs.filter(status='Active').count()
    mfa_count = admins_qs.filter(mfa_enforced=True).count()
    mfa_percent = round((mfa_count / total_admins * 100), 1) if total_admins > 0 else 0.0
    pending_count = admins_qs.filter(status='Pending Onboarding').count()
    deactivated_count = admins_qs.filter(status='Deactivated').count()
    schools_count = School.objects.count()

    school_admins_data = [
        {
            "id": a.admin_id,
            "name": a.name,
            "email": a.email,
            "phone": a.phone,
            "designation": a.designation,
            "school": a.school.name,
            "schoolId": a.school.code,
            "mfaEnabled": "Enabled" if a.mfa_enforced else "Disabled",
            "lastLogin": a.last_active.strftime("%Y-%m-%d %H:%M"),
            "status": "Active" if a.status == "Active" else "Inactive"
        }
        for a in admins_qs
    ]

    context = {
        "admins": admins_qs,
        "school_admins_json": json.dumps(school_admins_data),
        "total_admins": total_admins,
        "active_admins": active_admins,
        "mfa_percent": mfa_percent,
        "pending_count": pending_count,
        "deactivated_count": deactivated_count,
        "schools_count": schools_count,
    }
    return render(request, 'super-admin/school-admins/list.html', context)


@transaction.atomic
def school_admin_add(request):
    """
    Super Admin: Provision a new Campus Principal / Administrator.
    """
    schools = School.objects.all().order_by('name')
    if request.method == 'POST':
        name = request.POST.get('name', '').strip()
        designation = request.POST.get('designation', 'Principal & Primary Admin').strip()
        email = request.POST.get('email', '').strip()
        phone = request.POST.get('phone', '').strip()
        school_code = request.POST.get('school_id', '').strip()
        require_mfa = request.POST.get('require_mfa') in ['on', 'true', '1']

        school = get_object_or_404(schools, code=school_code)
        try:
            email = forms.EmailField().clean(email)
            user = save_school_admin_login(None, email, request.POST.get('password', ''), email)
        except ValidationError as exc:
            return invalid_form(exc)

        admin_id = f'ADM-{uuid.uuid4().hex[:12].upper()}'

        profile = SchoolAdminProfile.objects.create(
            user=user,
            school=school,
            admin_id=admin_id,
            name=name,
            email=email,
            phone=phone,
            designation=designation,
            mfa_enforced=require_mfa,
            status='Active'
        )

        log_admin_action(
            request,
            action_type="CREATE",
            domain="SchoolAdmin",
            target_id=profile.admin_id,
            description=f"Provisioned campus administrator {name} for {school.name}"
        )
        return redirect('/super-admin/school-admins/list.html')

    return render(request, 'super-admin/school-admins/add.html', {"schools": schools})


@transaction.atomic
def school_admin_edit(request):
    """
    Super Admin: Edit Campus Administrator profile & assignment.
    """
    admin_id = request.GET.get('id', '') or request.POST.get('id', '')
    profile = scoped_record(SchoolAdminProfile.objects.select_related('user', 'school'), admin_id, 'admin_id')
    schools = School.objects.all().order_by('name')

    if request.method == 'POST' and profile:
        profile.name = request.POST.get('name', profile.name).strip()
        profile.designation = request.POST.get('designation', profile.designation).strip()
        profile.email = request.POST.get('email', profile.email).strip()
        profile.phone = request.POST.get('phone', profile.phone).strip()

        school_code = request.POST.get('school', '').strip()
        if school_code:
            profile.school = get_object_or_404(schools, code=school_code)

        status = request.POST.get('status', 'Active')
        profile.status = 'Active' if status in ['Active', 'active'] else 'Deactivated'

        new_password = request.POST.get('password', '')
        new_username = request.POST.get('username', '').strip()
        admin_user = profile.user
        if admin_user or new_username or new_password:
            default_username = admin_user.username if admin_user else profile.email
            try:
                profile.user = save_school_admin_login(
                    admin_user, new_username or default_username, new_password, profile.email,
                )
            except ValidationError as exc:
                return invalid_form(exc)

        profile.save()

        log_admin_action(
            request,
            action_type="UPDATE",
            domain="SchoolAdmin",
            target_id=profile.admin_id,
            description=f"Updated profile for administrator {profile.name} ({profile.school.name})"
        )
        return redirect('/super-admin/school-admins/list.html')

    profile_dict = {
        "id": profile.admin_id if profile else "ADM-201",
        "name": profile.name if profile else "Dr. Ramesh Chandra Sharma",
        "designation": profile.designation if profile else "Principal & Primary Admin",
        "email": profile.email if profile else "principal@doonvalley.edu.in",
        "phone": profile.phone if profile else "+91 98101 23456",
        "school": profile.school.name if profile and profile.school else "Doon Valley Residential Academy",
        "status": profile.status if profile else "Active"
    }

    context = {
        "profile": profile,
        "profile_json": json.dumps(profile_dict),
        "schools": schools
    }
    return render(request, 'super-admin/school-admins/edit.html', context)


def school_admin_details(request):
    """
    Super Admin: 360° Dossier View of Campus Principal.
    """
    admin_id = request.GET.get('id', '')
    profile = SchoolAdminProfile.objects.filter(Q(admin_id=admin_id) | Q(pk=admin_id if admin_id.isdigit() else 0)).select_related('school').first()
    if not profile:
        profile = SchoolAdminProfile.objects.first()

    audit_logs = SystemAuditLog.objects.filter(
        Q(target_id=profile.admin_id if profile else '') | Q(actor=profile.name if profile else '')
    )[:5] if profile else []

    profile_dict = {
        "id": profile.admin_id if profile else "ADM-201",
        "name": profile.name if profile else "Dr. Ramesh Chandra Sharma",
        "designation": profile.designation if profile else "Principal & Primary Admin",
        "email": profile.email if profile else "principal@doonvalley.edu.in",
        "phone": profile.phone if profile else "+91 98101 23456",
        "school": profile.school.name if profile and profile.school else "Doon Valley Residential Academy",
        "mfaEnabled": "Enabled" if (profile and profile.mfa_enforced) else "Disabled",
        "lastLogin": profile.last_active.strftime("%Y-%m-%d %H:%M") if profile else "2026-11-10 08:42",
        "status": profile.status if profile else "Active"
    }

    context = {
        "profile": profile,
        "profile_json": json.dumps(profile_dict),
        "audit_logs": audit_logs,
    }
    return render(request, 'super-admin/school-admins/details.html', context)


# --- Kiosk Devices ---

def devices_list(request):
    """
    Super Admin: Fleet-wide Android Enterprise Kiosk Registry.
    """
    devices_qs = KioskDevice.objects.select_related('school').order_by('device_id')
    enrolled_qs = devices_qs.exclude(api_token_digest='')
    total_terminals = devices_qs.count()
    online_count = enrolled_qs.filter(status='Online').count()
    online_percent = round((online_count / total_terminals * 100), 1) if total_terminals > 0 else 0.0
    compliant_count = enrolled_qs.filter(kiosk_mode_locked=True).count()
    tamper_blocked_count = devices_qs.filter(status='Maintenance').count()

    devices_data = [
        {
            "id": d.device_id,
            "deviceName": d.name,
            "serialNumber": d.serial_number or "",
            "hardwareModel": d.hardware_model or "",
            "allowedGender": d.allowed_gender,
            "genderLabel": "Male Only" if d.allowed_gender == "Male" else ("Female Only" if d.allowed_gender == "Female" else "All Genders"),
            "school": d.school.name,
            "wingLocation": f"{d.hostel_block} · {d.assigned_wing}",
            "enrollmentStatus": "Enrolled" if d.api_token_digest else "Pending Enrollment",
            "kioskCompliance": "Compliant" if (d.api_token_digest and d.kiosk_mode_locked) else "Policy Update Pending",
            "onlineStatus": "Maintenance" if d.status == "Maintenance" else (d.status if d.api_token_digest else "Offline"),
            "lastHeartbeat": d.last_heartbeat.strftime("%Y-%m-%d %H:%M") if (d.last_heartbeat and d.api_token_digest) else "Awaiting enrollment",
            "status": "Active" if d.status != "Maintenance" else "Blocked"
        }
        for d in devices_qs
    ]

    context = {
        "devices": devices_qs,
        "devices_json": json.dumps(devices_data),
        "total_terminals": total_terminals,
        "online_count": online_count,
        "online_percent": online_percent,
        "compliant_count": compliant_count,
        "tamper_blocked_count": tamper_blocked_count,
    }
    return render(request, 'super-admin/devices/list.html', context)


class DeviceRegistrationForm(forms.Form):
    deviceName = forms.CharField(label='Terminal Label / Booth Name', max_length=128)
    school = forms.ModelChoiceField(label='Assigned School', queryset=School.objects.none(), to_field_name='code')
    allowed_gender = forms.ChoiceField(label='Gender Service Policy', choices=KioskDevice.GENDER_CHOICES)
    policy = forms.ChoiceField(label='Kiosk Profile', choices=KioskDevice.POLICY_CHOICES)
    wingLocation = forms.CharField(label='Hostel Wing', max_length=128, required=False)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['school'].queryset = School.objects.filter(status='Active').order_by('name')
        self.fields['school'].empty_label = 'Select an active school'
        for field in self.fields.values():
            field.widget.attrs['class'] = 's2d-select' if isinstance(field.widget, forms.Select) else 's2d-input'


@transaction.atomic
def device_register(request):
    """
    Super Admin: Provision, register, or reassign an Android Enterprise Kiosk.
    Hardware telemetry (model, manufacturer, OS, serial, app version) is populated by the device during enrollment/heartbeat.
    """
    device_id = request.GET.get('id', '') or request.POST.get('device_id', '')
    device = get_object_or_404(KioskDevice.objects.select_for_update(), device_id=device_id) if device_id else None
    initial = {
        'policy': device.policy_profile if device and device.policy_profile else 'dedicated',
        'allowed_gender': device.allowed_gender if device else 'All',
        'school': device.school.code if device else None,
        'deviceName': device.name if device else '',
        'wingLocation': device.assigned_wing if device else '',
    }
    is_post = request.method == 'POST'
    data = request.POST.copy() if is_post else None
    if is_post:
        for field in ('policy', 'allowed_gender'):
            data.setdefault(field, initial[field])
    form = DeviceRegistrationForm(data, initial=initial)
    if is_post and form.is_valid():
        values = form.cleaned_data
        school = values['school']
        wing = values['wingLocation'] or 'Main Hostel Wing'
        previous_gender = device.allowed_gender if device else None
        if device:
            if school.pk != device.school_id:
                revoke_device_credentials(device)
                device.assigned_students.clear()
                device.assigned_student = None
                device.assigned_warden = None
                device.assignment_type = 'Shared'
                device.status = 'Offline'
                device.kiosk_mode_locked = False
                DeviceAssignment.objects.filter(device=device, status='Active').update(status='Released')
            elif previous_gender != values['allowed_gender'] and values['allowed_gender'] in ('Male', 'Female'):
                mismatched = list(
                    device.assigned_students.exclude(gender__iexact=values['allowed_gender']).values_list('pk', flat=True)
                )
                if mismatched:
                    device.assigned_students.remove(*mismatched)
                    DeviceAssignment.objects.filter(device=device, student_id__in=mismatched, status='Active').update(status='Released')
                if device.assigned_student_id and (device.assigned_student.gender or '').casefold() != values['allowed_gender'].casefold():
                    device.assigned_student = None
                if not device.assigned_students.exists() and not device.assigned_student_id:
                    device.assignment_type = 'Shared'
                Student.objects.filter(session_device_id=device.device_id).update(
                    active_session_token=None, session_started_at=None, session_device_id='',
                )
            action_type = "UPDATE"
        else:
            device = KioskDevice(device_id=f'DEV-{uuid.uuid4().hex[:12].upper()}', status='Offline',
                                 assignment_type='Shared', kiosk_mode_locked=False)
            action_type = "CREATE"
        device.school = school
        device.name = values['deviceName']
        device.policy_profile = values['policy']
        device.assigned_wing = device.hostel_block = wing
        device.allowed_gender = values['allowed_gender']
        device.save()

        log_admin_action(
            request,
            action_type=action_type,
            domain="KioskDevice",
            target_id=device.device_id,
            description=f"Registered/Updated kiosk booth {device.name} at {device.school.name}"
        )
        return redirect(f'/super-admin/devices/details.html?id={device.device_id}')

    return render(request, 'super-admin/devices/register.html', {
        'device': device,
        'terminal_fields': [form['deviceName']],
        'allocation_fields': [form[key] for key in ('school', 'allowed_gender', 'policy', 'wingLocation')],
    }, status=400 if is_post else 200)


def device_details(request):
    """
    Super Admin: Hardware Dossier & Live MDM Telemetry.
    """
    device_id = request.GET.get('id', '')
    device = get_object_or_404(KioskDevice.objects.select_related('school'), device_id=device_id)

    device_dict = {
        "id": device.device_id,
        "deviceName": device.name,
        "serialNumber": device.serial_number or "",
        "hardwareModel": device.hardware_model or "",
        "manufacturer": device.manufacturer or "",
        "osVersion": device.os_version or "",
        "school": device.school.name,
        "wingLocation": device.assigned_wing,
        "onlineStatus": device.status,
        "batteryLevel": f"{device.battery_level}%" if device.battery_level is not None else "Not reported",
        "signalStrength": device.signal_strength or "Not reported",
        "lastHeartbeat": device.last_heartbeat.strftime("%Y-%m-%d %H:%M") if device.last_heartbeat else "Not reported"
    }

    recent_calls = CallRecord.objects.filter(
        Q(device_id=device.name) | Q(device_id=device.device_id), school_id=device.school_id
    ).order_by('-start_time')[:10] if device else []
    assigned_students = device.assigned_students.filter(school=device.school).order_by('name')

    context = {
        "device": device,
        "device_json": json.dumps(device_dict),
        "recent_calls": recent_calls,
        "assigned_students": assigned_students,
    }
    return render(request, 'super-admin/devices/details.html', context)


def _delete_kiosk_devices(request, devices):
    device_ids = [d.device_id for d in devices]
    Student.objects.filter(session_device_id__in=device_ids).update(
        active_session_token=None, session_started_at=None, session_device_id='',
    )
    for device in devices:
        log_admin_action(
            request, 'DELETE', 'KioskDevice', device.device_id,
            f'Deleted kiosk device {device.name} ({device.device_id}).',
        )
    KioskDevice.objects.filter(pk__in=[d.pk for d in devices]).delete()


@transaction.atomic
def device_admin_action(request):
    if request.method != 'POST':
        return JsonResponse({'error': 'POST_REQUIRED'}, status=405)
    device = get_object_or_404(
        KioskDevice.objects.select_for_update(), device_id=request.POST.get('device_id'),
    )
    action = request.POST.get('action')
    if action == 'delete':
        _delete_kiosk_devices(request, [device])
        return redirect('/super-admin/devices/list.html')
    if action == 'issue_enrollment':
        if not device_enabled(device):
            return HttpResponseBadRequest('Allow enrollment before issuing a token.')
        token = issue_enrollment_token(device)
        log_admin_action(request, 'UPDATE', 'KioskDevice', device.device_id,
                         'Issued a one-time kiosk enrollment credential.')
        response = render(request, 'super-admin/devices/enrollment.html', {'device': device, 'token': token})
        response['Cache-Control'] = 'no-store'
        response['Referrer-Policy'] = 'no-referrer'
        return response
    if action == 'block':
        revoke_device_credentials(device)
        device.status = 'Maintenance'
    elif action == 'allow_enrollment' and device.status == 'Maintenance':
        device.status = 'Offline'
    else:
        return HttpResponseBadRequest('Invalid device action.')

    device.save(update_fields=['status'])
    log_admin_action(request, 'UPDATE', 'KioskDevice', device.device_id,
                     f'Changed kiosk status to {device.status}.')
    return redirect(f'/super-admin/devices/details.html?id={device.device_id}')


@transaction.atomic
def device_delete(request):
    """Super Admin: Permanently delete one or more kiosk devices."""
    if request.method != 'POST':
        return JsonResponse({'error': 'POST_REQUIRED'}, status=405)
    data = _parse_admin_post_data(request)
    values = data.get('ids') if isinstance(data.get('ids'), list) else [data.get('device_id') or data.get('id')]
    targets = [str(x).strip() for x in (values or []) if x is not None and str(x).strip()]
    if not targets:
        return JsonResponse({'error': 'DEVICE_NOT_FOUND'}, status=404)

    devices = list(KioskDevice.objects.select_for_update().filter(device_id__in=targets))
    if len(devices) != len(set(targets)):
        return JsonResponse({'error': 'DEVICE_NOT_FOUND'}, status=404)

    _delete_kiosk_devices(request, devices)
    if request.headers.get('X-Requested-With') == 'XMLHttpRequest' or request.content_type == 'application/json':
        return JsonResponse({'status': 'success', 'deleted': len(devices)})
    return redirect('/super-admin/devices/list.html')


# --- Subscriptions & Payments ---

def subscriptions_overview(request):
    """
    Super Admin: Institutional SaaS Subscription Contracts & ARR Ledger.
    """
    subs_qs = CampusSubscription.objects.select_related('school', 'school__franchise').order_by('-id')
    arr_total_val = subs_qs.filter(status='Active').aggregate(t=Sum('contract_value'))['t'] or 0
    arr_total = f"₹{int(arr_total_val):,}" if arr_total_val > 0 else "₹0" 
    active_contracts = subs_qs.filter(status='Active').count()
    expiring_soon = subs_qs.filter(status='Expiring Soon').count()
    expired_contracts = subs_qs.filter(status__in=['Expired', 'Past Due']).count()

    subscriptions_data = [
        {
            "id": s.subscription_id,
            "school": s.school.name,
            "franchise": s.school.franchise.name if s.school.franchise else "Direct Institutional",
            "planName": s.plan_name,
            "studentSeats": s.student_seats,
            "deviceSeats": s.device_seats,
            "amount": float(s.contract_value),
            "expiryDate": s.expiry_date.strftime("%Y-%m-%d"),
            "autoRenew": "Auto-Renew Enabled" if s.auto_renew else "Manual Renewal",
            "status": s.status
        }
        for s in subs_qs
    ]

    context = {
        "subscriptions": subs_qs,
        "subscriptions_json": json.dumps(subscriptions_data),
        "arr_total": arr_total,
        "active_contracts": active_contracts,
        "expiring_soon": expiring_soon,
        "expired_contracts": expired_contracts,
    }
    return render(request, 'super-admin/subscriptions/overview.html', context)


class SubscriptionContractForm(forms.Form):
    planName = forms.ChoiceField(widget=forms.Select(attrs={'class': 's2d-select'}))
    studentSeats = forms.IntegerField(
        min_value=1, max_value=2_147_483_647, widget=forms.NumberInput(attrs={'class': 's2d-input'}),
    )
    deviceSeats = forms.IntegerField(
        min_value=1, max_value=2_147_483_647, widget=forms.NumberInput(attrs={'class': 's2d-input'}),
    )
    expiryDate = forms.DateField(
        input_formats=['%Y-%m-%d'],
        widget=forms.DateInput(format='%Y-%m-%d', attrs={'class': 's2d-input', 'type': 'date'}),
    )


@transaction.atomic
def subscription_create(request):
    """Create or edit a campus subscription contract."""
    schools = School.objects.all().order_by('name')
    subscription = None
    subscription_id = request.GET.get('id')
    if subscription_id is not None:
        subscription = get_object_or_404(CampusSubscription.objects.select_related('school'), subscription_id=subscription_id)
    plans = {
        'Enterprise Boarding Annual': ('₹8,40,000', 840000, 'Enterprise Boarding', 'Annual'),
        'Campus Growth Annual': ('₹5,90,000', 590000, 'Standard Campus', 'Annual'),
        'Standard Hostel Quarterly': ('₹1,85,000', 185000, 'Standard Campus', 'Quarterly'),
    }
    if subscription:
        plans[subscription.plan_name] = (
            f'₹{subscription.contract_value:,.2f}', subscription.contract_value, subscription.tier,
            subscription.billing_cycle,
        )

    initial = {
        'planName': subscription.plan_name if subscription else 'Enterprise Boarding Annual',
        'studentSeats': subscription.student_seats if subscription else 750,
        'deviceSeats': subscription.device_seats if subscription else 35,
        'expiryDate': subscription.expiry_date if subscription else timezone.localdate() + timedelta(days=365),
    }
    is_post = request.method == 'POST'
    data = request.POST.copy() if is_post else None
    if is_post:
        for field in ('planName', 'studentSeats', 'deviceSeats'):
            data.setdefault(field, initial[field])
    form = SubscriptionContractForm(data, initial=initial)
    form.fields['planName'].choices = [(name, f'{name} ({details[0]})') for name, details in plans.items()]
    school = subscription.school if subscription else None

    if is_post and not subscription:
        school = get_object_or_404(schools, code=data.get('school'))
    if is_post and form.is_valid():
        plan_name = form.cleaned_data['planName']
        action = 'UPDATE' if subscription else 'CREATE'
        new_subscription = subscription is None
        if new_subscription:
            subscription = CampusSubscription(
                subscription_id=f'SUB-{timezone.localdate().year}-{uuid.uuid4().hex[:12].upper()}',
                school=school,
            )
        updated_fields = ['student_seats', 'device_seats', 'expiry_date']
        if new_subscription or subscription.plan_name != plan_name:
            _, subscription.contract_value, subscription.tier, subscription.billing_cycle = plans[plan_name]
            subscription.plan_name = plan_name
            updated_fields.extend(['plan_name', 'contract_value', 'tier', 'billing_cycle'])
        subscription.student_seats = form.cleaned_data['studentSeats']
        subscription.device_seats = form.cleaned_data['deviceSeats']
        subscription.expiry_date = form.cleaned_data['expiryDate']
        if new_subscription:
            subscription.save()
        else:
            subscription.save(update_fields=updated_fields)
        log_admin_action(
            request, action_type=action, domain='CampusSubscription',
            target_id=subscription.subscription_id,
            description=f'Saved {subscription.plan_name} for {school.name} (₹{subscription.contract_value:,.2f}).',
        )
        return redirect('/super-admin/subscriptions/overview.html')

    return render(request, 'super-admin/subscriptions/create.html', {
        'schools': schools, 'subscription': subscription, 'selected_school': school, 'form': form,
    }, status=400 if is_post else 200)


def payments_overview(request):
    """
    Super Admin: Consolidated Payments Ledger across subscriptions and recharges.
    """
    txns_qs = FinancialTransaction.objects.select_related('school', 'franchise', 'student').order_by('-created_at')
    settled_val = txns_qs.filter(status='Successful').aggregate(t=Sum('amount'))['t'] or 0
    pending_val = txns_qs.filter(status='Pending').aggregate(t=Sum('amount'))['t'] or 0
    failed_val = txns_qs.filter(status='Failed').aggregate(t=Sum('amount'))['t'] or 0
    refunded_val = txns_qs.filter(status='Refunded').aggregate(t=Sum('amount'))['t'] or 0
    settled_volume = f"₹{settled_val:,.2f}"
    pending_volume = f"₹{pending_val:,.2f}"
    failed_volume = f"₹{failed_val:,.2f}"
    refunded_volume = f"₹{refunded_val:,.2f}"

    payments_data = [
        {
            "id": t.transaction_id,
            "date": t.created_at.strftime("%Y-%m-%d %H:%M"),
            "entity": t.school.name if t.school else "Direct Payment",
            "franchise": t.franchise.name if t.franchise else (t.school.franchise.name if t.school and t.school.franchise else "Direct"),
            "category": t.category,
            "method": t.payment_method,
            "reference": t.gateway_reference or t.transaction_id,
            "amount": float(t.amount),
            "status": t.status
        }
        for t in txns_qs
    ]

    context = {
        "transactions": txns_qs,
        "payments_json": json.dumps(payments_data),
        "settled_volume": settled_volume,
        "pending_volume": pending_volume,
        "failed_volume": failed_volume,
        "refunded_volume": refunded_volume,
    }
    return render(request, 'super-admin/payments/overview.html', context)


def payment_details(request):
    """
    Super Admin: Official Payment Receipt & Tax Invoice Inspector.
    """
    txn = get_object_or_404(
        FinancialTransaction.objects.select_related('school', 'franchise'), transaction_id=request.GET.get('id'),
    )
    return render(request, 'super-admin/payments/details.html', {'txn': txn})


# --- Call Logs & Reports ---

def call_history(request):
    """
    Super Admin: Fleet-wide Real-Time Call Telemetry Ledger.
    """
    calls_qs = CallRecord.objects.select_related('school', 'student').order_by('-start_time')[:250]

    call_history_data = [
        {
            "id": c.call_id,
            "studentName": c.student.name if c.student else "Student",
            "studentCode": c.student.calling_code if c.student else "",
            "school": c.school.name if c.school else "",
            "authorizedNumber": c.destination_number,
            "guardianName": c.call_type,
            "startTime": c.start_time.strftime("%Y-%m-%d %H:%M"),
            "dateOnly": c.start_time.strftime("%Y-%m-%d"),
            "duration": f"{c.duration_seconds // 60}m {c.duration_seconds % 60}s",
            "minutesUsed": c.minutes_deducted,
            "status": c.call_status
        }
        for c in calls_qs
    ]

    context = {
        "calls": calls_qs,
        "call_history_json": json.dumps(call_history_data),
    }
    return render(request, 'super-admin/call-history/index.html', context)


def reports_overview(request):
    """
    Super Admin: Multi-Campus Usage Analytics & Executive Report Generator.
    """
    schools_qs = School.objects.all().order_by('-enrolled_students')
    total_minutes = Student.objects.aggregate(t=Sum('remaining_minutes'))['t'] or 0
    total_students = Student.objects.count()
    active_students = Student.objects.filter(status='Active').count()
    inactive_students = Student.objects.filter(status__in=['Inactive', 'Suspended']).count()
    today = timezone.now().date()
    expiring_students = Student.objects.filter(status='Active', validity_expiry__lte=today + timedelta(days=14), validity_expiry__gte=today).count()

    school_usage_categories = []
    school_usage_data = []
    for s in schools_qs[:10]:
        mins = CallRecord.objects.filter(school=s).aggregate(m=Sum('minutes_deducted'))['m'] or 0
        school_usage_categories.append(s.name)
        school_usage_data.append(int(mins))

    has_usage_data = any(v > 0 for v in school_usage_data)
    student_health_data = [active_students, expiring_students, inactive_students] if total_students > 0 else []

    superadmin_charts = {
        "schoolUsage": {
            "categories": school_usage_categories if has_usage_data else [],
            "data": school_usage_data if has_usage_data else []
        },
        "studentStatus": {
            "categories": ['Active Accounts', 'Expiring <14d', 'Inactive / Expired'] if total_students > 0 else [],
            "data": student_health_data
        }
    }

    schools_data = [
        {
            "id": s.code,
            "code": s.code,
            "name": s.name,
            "city": s.city,
            "franchise": s.franchise.name if s.franchise else s.franchise_name_cache or "Unassigned",
            "adminName": s.admin_name,
            "adminEmail": s.admin_email,
            "students": s.students.count(),
            "studentSeats": s.student_seats or 50,
            "activeStudents": s.students.filter(status='Active').count(),
            "subscriptionPlan": s.subscription_plan or "Enterprise Boarding",
            "subscriptionStatus": s.subscription_status or "Active",
            "status": s.status
        }
        for s in schools_qs
    ]

    context = {
        "schools": schools_qs,
        "schools_json": json.dumps(schools_data),
        "total_minutes": total_minutes,
        "total_students": total_students,
        "active_students": active_students,
        "superadmin_charts_json": json.dumps(superadmin_charts),
    }
    return render(request, 'super-admin/reports/index.html', context)


def export_reports_csv(request):
    """
    Super Admin: Export Executive CSV Performance Report.
    """
    response = HttpResponse(content_type='text/csv')
    response['Content-Disposition'] = 'attachment; filename="super-admin-executive-report.csv"'

    writer = csv.writer(response)
    writer.writerow([
        "School Code", "Campus Name", "City", "Franchise Partner",
        "Enrolled Students", "Active Boarders", "Kiosk Devices", "Daily Duration Cap", "Subscription Status"
    ])

    for s in School.objects.select_related('franchise').all().order_by('code'):
        writer.writerow([
            s.code,
            s.name,
            s.city,
            s.franchise.name if s.franchise else "Direct",
            s.enrolled_students,
            s.active_students,
            s.device_count,
            s.daily_duration_cap,
            s.subscription_status
        ])

    return response


# --- Platform Settings ---

@transaction.atomic
def settings_general(request):
    """
    Super Admin: Global Platform Governance & Operator Identity Settings.
    """
    settings = PlatformSetting.get_settings()
    if request.method == 'POST':
        settings.platform_title = request.POST.get('platform_name', settings.platform_title).strip()
        settings.support_email = request.POST.get('support_email', settings.support_email).strip()
        settings.save()

        admin_name = (request.POST.get('admin_name') or '').strip()
        admin_email = (request.POST.get('admin_email') or '').strip()
        if getattr(request, 'user', None) and request.user.is_authenticated:
            user_updates = []
            if admin_name:
                parts = admin_name.split(None, 1)
                request.user.first_name = parts[0][:150]
                request.user.last_name = parts[1][:150] if len(parts) > 1 else ''
                user_updates.extend(['first_name', 'last_name'])
            if admin_email:
                request.user.email = admin_email
                user_updates.append('email')
            if user_updates:
                request.user.save(update_fields=user_updates)

        log_admin_action(
            request,
            action_type="UPDATE",
            domain="PlatformSettings",
            target_id="general",
            description="Updated global platform identity and operator settings"
        )
        return redirect('/super-admin/settings/general.html')

    return render(request, 'super-admin/settings/general.html', {"settings": settings})


@transaction.atomic
def settings_notifications(request):
    """
    Super Admin: SMS Gateway Config & Notification Policy Settings.
    """
    settings = PlatformSetting.get_settings()
    if request.method == 'POST':
        subject = (request.POST.get('subject') or settings.validity_notice_subject).strip()
        body = (request.POST.get('body') or settings.validity_notice_body).strip()
        if not subject or not body or len(subject) > 160 or len(body) > 2000:
            return HttpResponseBadRequest('Enter a subject up to 160 characters and a message up to 2,000 characters.')
        settings.validity_notice_subject = subject
        settings.validity_notice_body = body
        settings.sms_sender_id = (request.POST.get('sms_sender_id') or settings.sms_sender_id).strip()[:32]
        try:
            settings.low_balance_threshold_minutes = max(1, int(request.POST.get('threshold') or settings.low_balance_threshold_minutes or 15))
        except (TypeError, ValueError):
            pass
        settings.save()

        log_admin_action(
            request,
            action_type="UPDATE",
            domain="Notifications",
            target_id="sms-gateway",
            description=f"Updated validity notification template, SMS sender ID ({settings.sms_sender_id}), and low-balance threshold."
        )
        return redirect('/super-admin/settings/notifications.html')

    notification_logs = SystemAuditLog.objects.filter(target_domain="Notifications").order_by('-timestamp')[:25]
    return render(request, 'super-admin/settings/notifications.html', {
        "settings": settings,
        "notification_logs": notification_logs,
    })


def settings_audit_logs(request):
    """
    Super Admin: Immutable Administrative Audit Log Ledger.
    """
    logs_qs = SystemAuditLog.objects.all().order_by('-timestamp')[:200]

    audit_logs_data = [
        {
            "timestamp": a.timestamp.strftime("%Y-%m-%d %H:%M"),
            "actor": a.actor,
            "module": a.target_domain,
            "action": a.description,
            "target": a.target_id,
            "ipAddress": a.ip_address or "—",
            "severity": "Critical" if a.action_type in ["POLICY_OVERRIDE", "TERMINAL_LOCKDOWN", "DELETE"] else ("Warning" if a.action_type == "UPDATE" else "Info")
        }
        for a in logs_qs
    ]

    context = {
        "audit_logs": logs_qs,
        "audit_logs_data": audit_logs_data,
    }
    return render(request, 'super-admin/settings/audit-logs.html', context)


@transaction.atomic
def headquarters_roles(request):
    if not request.user.is_superuser:
        raise PermissionDenied('Only Super Admin accounts can manage roles.')

    prefix = 'HQ: '
    roles = Group.objects.filter(name__startswith=prefix).order_by('name')
    role_id = request.GET.get('id')
    role = scoped_record(roles, role_id, 'name') if role_id else None
    staff = User.objects.filter(is_staff=True, is_superuser=False).order_by('username')
    allowed_codes = {module.permission() for module in HEADQUARTERS_MODULES}
    allowed_codes |= {module.permission(True) for module in HEADQUARTERS_MODULES if module.writable}

    if request.method == 'POST':
        action = request.POST.get('action')
        if action == 'delete':
            if role is None:
                raise Http404('Role not found.')
            log_admin_action(request, 'DELETE', 'Headquarters Roles', role.pk, f'Deleted role {role.name}.')
            role.delete()
            messages.success(request, 'Role deleted.')
            return redirect(request.path)
        if action == 'create_staff':
            if role is None:
                raise Http404('Role not found.')
            username = request.POST.get('username', '').strip()
            password = request.POST.get('password', '')
            user = User(username=username, is_staff=True)
            try:
                user._meta.get_field('username').clean(username, user)
                validate_portal_password(password, user)
            except ValidationError as exc:
                return invalid_form(exc)
            if User.objects.filter(username__iexact=username).exists():
                return HttpResponseBadRequest('That username is already assigned.')
            user.set_password(password)
            user.save()
            user.groups.add(role)
            log_admin_action(request, 'CREATE', 'Headquarters Staff', user.pk, f'Created {username} with role {role.name}.')
            messages.success(request, 'Headquarters staff account created.')
            return redirect(f'{request.path}?id={role.pk}')
        if action != 'save':
            return HttpResponseBadRequest('Select a role management action.')

        name = request.POST.get('name', '').strip()
        codes = set(request.POST.getlist('permissions'))
        if not name or len(name) > 150 - len(prefix):
            return HttpResponseBadRequest('Enter a role name up to 146 characters.')
        if codes - allowed_codes:
            return HttpResponseBadRequest('Select permissions from the listed headquarters modules.')
        duplicates = roles.filter(name__iexact=prefix + name)
        if role:
            duplicates = duplicates.exclude(pk=role.pk)
        if duplicates.exists():
            return HttpResponseBadRequest('That role already exists.')
        member_field = forms.ModelMultipleChoiceField(queryset=staff, required=False)
        try:
            members = member_field.clean(request.POST.getlist('members'))
        except ValidationError as exc:
            return invalid_form(exc)

        action_type = 'UPDATE' if role else 'CREATE'
        role = role or Group()
        role.name = prefix + name
        role.save()
        role.permissions.set(Permission.objects.filter(content_type__app_label='Source2Destination', codename__in=codes))
        role.user_set.set(members)
        log_admin_action(request, action_type, 'Headquarters Roles', role.pk,
                         f'Saved permissions and staff assignments for role {name}.')
        messages.success(request, 'Role and staff assignments saved.')
        return redirect(f'{request.path}?id={role.pk}')

    view_options = []
    selected = set(role.permissions.values_list('codename', flat=True)) if role else set()
    for module in HEADQUARTERS_MODULES:
        view_options.append({
            'label': module.label, 'view': module.permission(),
            'manage': module.permission(True) if module.writable else None,
            'view_selected': module.permission() in selected,
            'manage_selected': module.writable and module.permission(True) in selected,
        })
    return render(request, 'super-admin/settings/roles.html', {
        'roles': [(group.pk, group.name.removeprefix(prefix)) for group in roles],
        'role': role, 'role_name': role.name.removeprefix(prefix) if role else '',
        'permission_options': view_options,
        'staff': staff, 'assigned_ids': set(role.user_set.values_list('pk', flat=True)) if role else set(),
    })


def _parse_admin_post_data(request):
    data = {}
    if request.body:
        try:
            data = json.loads(request.body.decode('utf-8'))
        except Exception:
            pass
    if not isinstance(data, dict) or not data:
        data = request.POST.dict()
    return data


@transaction.atomic
def school_toggle_status(request):
    """Super Admin: Toggle active/suspended status for single or batch schools."""
    if request.method != "POST":
        return JsonResponse({"error": "POST_REQUIRED", "message": "Method not allowed"}, status=405)
    data = _parse_admin_post_data(request)
    code = (data.get('school_code') or data.get('id') or data.get('code') or '').strip()
    ids = data.get('ids') or data.get('school_codes') or []
    target_status = (data.get('status') or 'Active').strip()
    if target_status not in ['Active', 'Suspended']:
        target_status = 'Active' if 'act' in target_status.lower() else 'Suspended'

    target_codes = []
    if isinstance(ids, list) and ids:
        target_codes = [str(x).strip() for x in ids if str(x).strip()]
    elif code:
        target_codes = [code]

    updated = School.objects.filter(code__in=target_codes).update(status=target_status)
    log_admin_action(
        request,
        action_type="UPDATE",
        domain="School Management",
        target_id=",".join(target_codes),
        description=f"Status set to {target_status} for {updated} school(s)."
    )
    return JsonResponse({
        "status": "success",
        "new_status": target_status,
        "count": updated,
        "message": f"Updated {updated} school(s) to {target_status}."
    })


@transaction.atomic
def franchise_toggle_status(request):
    """Super Admin: Toggle active/suspended status for franchise partner."""
    if request.method != "POST":
        return JsonResponse({"error": "POST_REQUIRED"}, status=405)
    data = _parse_admin_post_data(request)
    target_id = (data.get('franchise_id') or data.get('id') or data.get('code') or '').strip()
    ids = data.get('ids') or []
    target_status = (data.get('status') or 'Active').strip()
    if target_status not in ['Active', 'Suspended']:
        target_status = 'Active' if 'act' in target_status.lower() else 'Suspended'

    targets = [str(x).strip() for x in ids if str(x).strip()] if ids else ([target_id] if target_id else [])
    qs = Franchise.objects.filter(Q(code__in=targets) | Q(id__in=[int(x) for x in targets if x.isdigit()]))
    updated = qs.update(status=target_status)
    log_admin_action(
        request,
        action_type="UPDATE",
        domain="Franchise Management",
        target_id=",".join(targets),
        description=f"Franchise partner status set to {target_status}."
    )
    return JsonResponse({
        "status": "success",
        "new_status": target_status,
        "count": updated
    })


@transaction.atomic
def school_admin_toggle_status(request):
    """Change only the targeted school administrator profiles and their linked accounts."""
    if request.method != 'POST':
        return JsonResponse({"error": "POST_REQUIRED"}, status=405)
    data = _parse_admin_post_data(request)
    status = data.get('status')
    if status not in ('Active', 'Inactive', 'Deactivated'):
        return JsonResponse({'error': 'INVALID_STATUS'}, status=400)

    values = data.get('ids')
    if not isinstance(values, list):
        values = [data.get('admin_id') or data.get('id')]
    targets = {str(x).strip() for x in values if x is not None and str(x).strip()}
    ids = {int(x) for x in targets if x.isascii() and x.isdecimal() and len(x) <= 18}
    profiles = list(SchoolAdminProfile.objects.select_for_update().filter(
        Q(admin_id__in=targets) | Q(pk__in=ids),
    ))
    if not targets or any(
        not any(p.admin_id == target or str(p.pk) == target for p in profiles)
        for target in targets
    ):
        return JsonResponse({'error': 'ADMINISTRATOR_NOT_FOUND'}, status=404)
    if any(p.user_id and (p.user.is_superuser or p.user.is_staff) for p in profiles):
        return JsonResponse({'error': 'PROTECTED_ACCOUNT'}, status=403)

    is_active = status == 'Active'
    saved_status = 'Active' if is_active else 'Deactivated'
    for profile in profiles:
        profile.status = saved_status
        profile.save(update_fields=['status'])
        if profile.user_id:
            User.objects.filter(pk=profile.user_id, is_superuser=False, is_staff=False).update(is_active=is_active)
        log_admin_action(request, 'UPDATE', 'School Administrators', profile.admin_id,
                         f'School administrator set to {saved_status}.')
    if data.get('return_to_detail') and len(profiles) == 1:
        return redirect(f'/super-admin/school-admins/details.html?id={profiles[0].admin_id}')
    return JsonResponse({'status': 'success', 'new_status': saved_status, 'is_active': is_active, 'count': len(profiles)})


@transaction.atomic
def device_toggle_status(request):
    """Super Admin: Block or allow re-enrollment for kiosk devices across schools."""
    if request.method != 'POST':
        return JsonResponse({'error': 'POST_REQUIRED'}, status=405)
    data = _parse_admin_post_data(request)
    target = (data.get('status') or '').strip()
    block_targets = {'Blocked', 'Suspended', 'Maintenance', 'Inactive'}
    allow_targets = {'Active', 'Available', 'Online'}
    if target not in block_targets and target not in allow_targets:
        return JsonResponse({'error': 'INVALID_STATUS'}, status=400)
    values = data.get('ids') if isinstance(data.get('ids'), list) else [data.get('device_id') or data.get('id')]
    targets = [str(x).strip() for x in (values or []) if x is not None and str(x).strip()]
    if not targets:
        return JsonResponse({'error': 'DEVICE_NOT_FOUND'}, status=404)

    qs = KioskDevice.objects.select_for_update().filter(device_id__in=targets)
    devices = list(qs)
    if len(devices) != len(set(targets)):
        return JsonResponse({'error': 'DEVICE_NOT_FOUND'}, status=404)

    for device in devices:
        if target in block_targets:
            revoke_device_credentials(device)
            device.status = 'Maintenance'
            device.save(update_fields=['status'])
        elif device.status == 'Maintenance':
            device.status = 'Offline'
            device.save(update_fields=['status'])
        log_admin_action(request, 'UPDATE', 'KioskDevice', device.device_id,
                         f'Changed kiosk status via table toggle to {device.status}.')
    return JsonResponse({'status': 'success', 'new_status': target, 'count': len(devices)})


@transaction.atomic
def subscription_renew(request):
    """Super Admin: Renew campus subscription term by +1 or more years."""
    if request.method != "POST":
        return JsonResponse({"error": "POST_REQUIRED"}, status=405)
    data = _parse_admin_post_data(request)
    try:
        years = read_integer(data.get('years', 1), 'Renewal term (years)', 1, 100)
    except ValidationError as exc:
        return JsonResponse({'error': 'INVALID_RENEWAL_TERM', 'message': exc.messages[0]}, status=400)

    subscriptions = CampusSubscription.objects.select_for_update().select_related('school')
    identifier = data.get('subscription_id') or data.get('id')
    try:
        if identifier:
            sub = scoped_record(subscriptions, identifier, 'subscription_id')
        else:
            school_code = data.get('school_code') or data.get('school')
            sub = subscriptions.filter(school__code=school_code).order_by('-start_date', '-pk').first()
            if sub is None:
                sub = scoped_record(subscriptions, school_code, 'subscription_id')
    except Http404:
        return JsonResponse({'error': 'SUBSCRIPTION_NOT_FOUND', 'message': 'Subscription not found.'}, status=404)

    base_date = max(sub.expiry_date, timezone.localdate())
    expiry_year = base_date.year + years
    if expiry_year > 9999:
        return JsonResponse({'error': 'INVALID_EXPIRY_DATE', 'message': 'Renewal exceeds the valid date range.'}, status=400)
    last_day = monthrange(expiry_year, base_date.month)[1]
    new_expiry_date = base_date.replace(year=expiry_year, day=min(base_date.day, last_day))
    sub.expiry_date = new_expiry_date
    sub.status = 'Active'
    sub.save(update_fields=['expiry_date', 'status'])
    if sub.school.status != 'Active':
        sub.school.status = 'Active'
        sub.school.save(update_fields=['status'])

    log_admin_action(
        request, action_type='UPDATE', domain='Subscription Management',
        target_id=sub.subscription_id, description=f'Subscription renewed through {new_expiry_date}.',
    )
    return JsonResponse({
        'status': 'success', 'school': sub.school.name, 'expiry_date': new_expiry_date.isoformat(),
        'new_status': sub.status,
    })



def render_admin_page(request, path):
    """Render any other Super Admin subpage dynamically."""
    clean_path = os.path.normpath(path).replace('\\', '/').strip('/')
    if clean_path.startswith('..'):
        raise Http404("Invalid template path")

    candidates = []
    if clean_path.endswith('.html'):
        candidates.append(f"super-admin/{clean_path}")
    else:
        candidates.extend([
            f"super-admin/{clean_path}.html",
            f"super-admin/{clean_path}/index.html",
            f"super-admin/{clean_path}",
        ])

    for template_name in candidates:
        try:
            get_template(template_name)
            return render(request, template_name)
        except (TemplateDoesNotExist, PermissionError):
            continue

    raise Http404(f"Super Admin template '{clean_path}' not found")
