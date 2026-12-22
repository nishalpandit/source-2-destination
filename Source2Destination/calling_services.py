"""
Business logic for calling rules, schedules, student validity, and call sessions.
"""
import math
import re
import uuid
from datetime import datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from django.utils import timezone
from django.db import transaction
from django.db.models import Q
from .models import (
    School, Student, Guardian, GlobalDurationRule, CampusDurationRule,
    CallingScheduleRule, StudentScheduleException, GlobalValidityRule,
    RechargePlan, StudentRecharge, ValidityExtensionLog, FinancialTransaction,
    CallRecord, CallingSession, KioskDevice, PlatformSetting
)


def get_global_duration_rule():
    """Retrieve or initialize default global duration ceilings."""
    rule = GlobalDurationRule.objects.first()
    if not rule:
        rule = GlobalDurationRule.objects.create(
            default_call_duration=12,
            hard_max_call_duration=20,
            max_daily_student_cap=30,
            max_weekly_student_cap=105,
            low_balance_warn_sec=60
        )
    return rule


def get_global_validity_rule():
    """Retrieve or initialize default global validity policy."""
    rule = GlobalValidityRule.objects.first()
    if not rule:
        rule = GlobalValidityRule.objects.create(
            grace_period_hours=72,
            reminder_days="14,7,3,1",
            preserve_unused_minutes=True,
            auto_suspend_on_expiry=True
        )
    return rule


class CallingDurationEngine:
    """Calculates per-call and daily duration limits for a student."""
    SCHOOL_SCOPE = 'School-Wide Default'

    @classmethod
    def campus_rule(cls, school):
        return CampusDurationRule.objects.filter(
            school=school, scope=cls.SCHOOL_SCOPE, academic_class__isnull=True
        ).order_by('pk').first()

    @classmethod
    def campus_limits(cls, school, global_rule):
        rule = cls.campus_rule(school)
        daily_cap = school.daily_duration_cap or global_rule.max_daily_student_cap
        per_call = rule.max_call_duration if rule else daily_cap
        if rule:
            daily_cap = min(daily_cap, rule.daily_cumulative_limit)
        return min(per_call, daily_cap), daily_cap

    @staticmethod
    def class_rule(school, class_name):
        rules = CampusDurationRule.objects.filter(school=school).order_by('pk')
        rule = rules.filter(academic_class__school=school, academic_class__name__iexact=class_name,
                            academic_class__status='Active').first()
        if rule:
            return rule

        # Keep existing wing rules for the grades they were configured for.
        grade = re.match(r'(?:grade|class)\s*(7|8|11|12)\b', class_name.strip(), re.IGNORECASE)
        if re.search(r'\bjunior\b', class_name, re.IGNORECASE) or (grade and grade[1] in {'7', '8'}):
            scopes = ('Grades 7\u20138 (Junior Wing)', 'Junior Wing (Grades 7\u20138)')
        elif grade:
            scopes = ('Grades 11\u201312 (Senior Wing)',)
        else:
            return None
        return rules.filter(academic_class__isnull=True, scope__in=scopes).first()

    @staticmethod
    def _school_tz(student):
        try:
            return ZoneInfo(student.school.timezone) if (student and student.school) else timezone.get_default_timezone()
        except (ValueError, ZoneInfoNotFoundError):
            return timezone.get_default_timezone()

    @classmethod
    def seconds_used_today(cls, student):
        zone = cls._school_tz(student)
        today = timezone.localdate(timezone=zone)
        start = datetime.combine(today, time.min, tzinfo=zone)
        end = datetime.combine(today + timedelta(days=1), time.min, tzinfo=zone)
        records = CallRecord.objects.filter(
            school=student.school, student=student, start_time__gte=start, start_time__lt=end,
            call_status='Completed',
        ).values_list('duration_seconds', 'minutes_deducted')
        return sum(seconds or minutes * 60 for seconds, minutes in records)

    @classmethod
    def minutes_used_today(cls, student):
        return round(cls.seconds_used_today(student) / 60, 2)

    @classmethod
    def calls_made_this_week(cls, student):
        school_timezone = cls._school_tz(student)
        today = timezone.localdate(timezone=school_timezone)
        week_start_date = today - timedelta(days=today.weekday())
        start = datetime.combine(week_start_date, time.min, tzinfo=school_timezone)
        end = start + timedelta(days=7)
        return CallRecord.objects.filter(
            school=student.school, student=student, start_time__gte=start, start_time__lt=end,
            call_status='Completed',
        ).exclude(call_id__startswith='SOS-').count()

    @classmethod
    def resolve_limits(cls, student):
        global_rule = get_global_duration_rule()
        school = student.school if student else None
        frequency_type = getattr(school, 'calling_frequency_type', 'daily') if school else 'daily'
        billing_plan_type = effective_billing_type(student) if student else (getattr(school, 'billing_plan_type', 'validity') if school else 'validity')
        auto_cutoff = 5
        weekly_call_limit = getattr(school, 'weekly_call_limit', 1) if school else 1
        weekly_max_duration = getattr(school, 'weekly_max_call_duration', 10) if school else 10
        rate_per_minute = float(getattr(school, 'rate_per_minute', 1) or 1)

        max_call_cap = global_rule.hard_max_call_duration
        daily_cap = global_rule.max_daily_student_cap

        if school:
            if frequency_type == 'weekly':
                max_call_cap = weekly_max_duration
                campus_rule = cls.campus_rule(school)
                if campus_rule:
                    max_call_cap = min(max_call_cap, campus_rule.max_call_duration)
            else:
                max_call_cap, daily_cap = cls.campus_limits(school, global_rule)
            class_rule = cls.class_rule(school, student.class_name)
            if class_rule:
                max_call_cap = min(max_call_cap, class_rule.max_call_duration)
                daily_cap = min(daily_cap, class_rule.daily_cumulative_limit)

        if student and student.daily_limit_min and frequency_type == 'daily':
            daily_cap = min(daily_cap, student.daily_limit_min)

        if frequency_type == 'weekly':
            per_call_cap = min(max_call_cap, weekly_max_duration)
        else:
            per_call_cap = min(max_call_cap, daily_cap)

        if billing_plan_type == 'validity' and auto_cutoff:
            per_call_cap = min(per_call_cap, auto_cutoff)

        available_seconds = RechargeService.available_seconds(student) if student else 0
        effective_seconds = per_call_cap * 60
        if billing_plan_type == 'pay_per_minute':
            effective_seconds = min(effective_seconds, available_seconds)

        daily_used_seconds = cls.seconds_used_today(student) if frequency_type == 'daily' and student else 0
        daily_remaining_seconds = max(0, daily_cap * 60 - daily_used_seconds)
        if frequency_type == 'daily':
            effective_seconds = min(effective_seconds, daily_remaining_seconds)

        calls_this_week = cls.calls_made_this_week(student) if student else 0
        weekly_calls_remaining = max(0, weekly_call_limit - calls_this_week)

        return {
            "hard_max_call_duration": global_rule.hard_max_call_duration,
            "max_daily_student_cap": global_rule.max_daily_student_cap,
            "low_balance_warn_sec": global_rule.low_balance_warn_sec,
            "calling_frequency_type": frequency_type,
            "billing_plan_type": billing_plan_type,
            "auto_cutoff_minutes": auto_cutoff,
            "rate_per_minute": rate_per_minute,
            "effective_per_call_limit": round(effective_seconds / 60, 2),
            "effective_call_seconds": effective_seconds,
            "effective_daily_cap": daily_cap,
            "daily_used": round(daily_used_seconds / 60, 2),
            "daily_remaining": round(daily_remaining_seconds / 60, 2),
            "daily_remaining_seconds": daily_remaining_seconds,
            "weekly_call_limit": weekly_call_limit,
            "weekly_max_call_duration": weekly_max_duration,
            "calls_this_week": calls_this_week,
            "weekly_calls_remaining": weekly_calls_remaining,
            "remaining_minutes": round(available_seconds / 60, 2) if billing_plan_type == "pay_per_minute" else (student.remaining_minutes if student else 0),
            "remaining_seconds": available_seconds if billing_plan_type == "pay_per_minute" else None,
        }


class CallingScheduleEngine:
    """Checks whether outgoing calls are permitted at the current time."""
    DAY_ABBREVIATIONS = ["MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN"]

    @classmethod
    def _matching_rules(cls, queryset, current_day, previous_day, current_time):
        from .schedule_forms import expand_days
        matches = []
        for sched in queryset:
            days = expand_days(sched.days_of_week)
            if sched.start_time < sched.end_time:
                matches_now = current_day in days and sched.start_time <= current_time < sched.end_time
            else:
                matches_now = (
                    (current_day in days and current_time >= sched.start_time)
                    or (previous_day in days and current_time < sched.end_time)
                )
            if matches_now:
                matches.append(sched)
        return matches

    @classmethod
    def is_call_allowed(cls, student, check_dt=None):
        """
        Check if student can place a call right now.
        Hierarchy:
        1. Active StudentScheduleException (if time matches)
        2. Global restricted rules (cannot be bypassed by Franchise or School Admin)
        3. Franchise restricted rules (cannot be bypassed by School Admin)
        4. School-wide restricted rules (cannot be bypassed by Class rules)
        5. Effective schedule tier: Class -> School -> Franchise -> Global -> Default (17:00-21:00)
        Returns (is_allowed: bool, reason: str, window_type: str)
        """
        if check_dt is None:
            check_dt = timezone.localtime(timezone=CallingDurationEngine._school_tz(student))

        current_day = cls.DAY_ABBREVIATIONS[check_dt.weekday()]
        previous_day = cls.DAY_ABBREVIATIONS[(check_dt.weekday() - 1) % 7]
        current_time = check_dt.time()

        # Check 1: Student-wise timezone exception
        if student:
            exception = StudentScheduleException.objects.filter(
                student=student,
                valid_until__gte=check_dt.date()
            ).first()
            if exception:
                try:
                    parts = exception.allowed_window.replace(' ', '').split('–')
                    if len(parts) == 1:
                        parts = exception.allowed_window.replace(' ', '').split('-')
                    if len(parts) == 2:
                        s_h, s_m = map(int, parts[0].split(':'))
                        e_h, e_m = map(int, parts[1].split(':'))
                        if time(s_h, s_m) <= current_time <= time(e_h, e_m):
                            return True, "Call permitted under active student exception window.", "exception"
                except Exception:
                    pass

        school = student.school if student else None
        franchise = school.franchise if (school and school.franchise) else None

        # Check 2: Upper-tier restrictions CANNOT be bypassed by lower tiers
        global_restricted = cls._matching_rules(
            CallingScheduleRule.objects.filter(
                school__isnull=True, franchise__isnull=True, policy_type='restricted', is_active=True
            ),
            current_day, previous_day, current_time
        )
        if global_restricted:
            rule = global_restricted[0]
            return False, f"Restricted by global rule: {rule.name}.", "restricted"

        if franchise:
            franchise_restricted = cls._matching_rules(
                CallingScheduleRule.objects.filter(
                    franchise=franchise, school__isnull=True, policy_type='restricted', is_active=True
                ),
                current_day, previous_day, current_time
            )
            if franchise_restricted:
                rule = franchise_restricted[0]
                return False, f"Restricted by franchise rule: {rule.name}.", "restricted"

        if school:
            school_restricted = cls._matching_rules(
                CallingScheduleRule.objects.filter(
                    school=school, academic_class__isnull=True, policy_type='restricted', is_active=True
                ),
                current_day, previous_day, current_time
            )
            if school_restricted:
                rule = school_restricted[0]
                return False, f"Restricted by school rule: {rule.name}.", "restricted"

        # Check 3: Resolve effective schedule tier (Class -> School -> Franchise -> Global)
        schedules = CallingScheduleRule.objects.none()
        if school and student and student.class_name:
            class_qs = CallingScheduleRule.objects.filter(
                school=school, academic_class__name__iexact=student.class_name, is_active=True
            )
            if class_qs.exists():
                schedules = class_qs

        if not schedules.exists() and school is not None:
            school_qs = CallingScheduleRule.objects.filter(
                school=school, academic_class__isnull=True, is_active=True
            )
            if school_qs.exists():
                schedules = school_qs

        if not schedules.exists() and franchise is not None:
            franchise_qs = CallingScheduleRule.objects.filter(
                franchise=franchise, school__isnull=True, is_active=True
            )
            if franchise_qs.exists():
                schedules = franchise_qs

        if not schedules.exists():
            global_qs = CallingScheduleRule.objects.filter(
                school__isnull=True, franchise__isnull=True, is_active=True
            )
            if global_qs.exists():
                schedules = global_qs

        if not schedules.exists():
            if time(17, 0) <= current_time < time(21, 0):
                return True, "Within regular evening hostel calling hours.", "allowed"
            return False, "Calling disallowed outside evening hostel window (17:00 – 21:00).", "restricted"

        matches = cls._matching_rules(schedules, current_day, previous_day, current_time)
        if matches:
            priority = {'restricted': 0, 'supervised': 1, 'allowed': 2}
            sched = min(matches, key=lambda rule: (priority[rule.policy_type], rule.pk))
            return sched.policy_type != 'restricted', f'{sched.get_policy_type_display()} window: {sched.name}.', sched.policy_type

        return False, "Current time is outside authorized campus calling slots.", "restricted"


class ValidityService:
    """Tracks account validity status, grace periods, and bulk extensions."""
    @classmethod
    def evaluate(cls, student):
        """
        Returns full status dossier:
        { 'status': 'Active'|'Expiring'|'Grace Period'|'Expired', 'days_left': int, 'is_usable': bool }
        """
        if not student.validity_expiry:
            return {"status": "Active", "days_left": 999, "is_usable": True}

        expiry = student.validity_expiry
        if isinstance(expiry, str):
            try:
                expiry = datetime.strptime(expiry[:10], "%Y-%m-%d").date()
            except ValueError:
                return {"status": "Active", "days_left": 999, "is_usable": True}

        today = timezone.localdate()
        diff = (expiry - today).days

        rule = get_global_validity_rule()
        grace_days = max(1, (rule.grace_period_hours + 23) // 24) if rule.grace_period_hours > 0 else 0

        if diff >= 14:
            return {"status": "Active", "days_left": diff, "is_usable": True}
        elif 0 <= diff < 14:
            return {"status": "Expiring", "days_left": diff, "is_usable": True}
        elif -grace_days <= diff < 0:
            return {"status": "Grace Period", "days_left": diff, "is_usable": True}
        else:
            return {"status": "Expired", "days_left": diff, "is_usable": not rule.auto_suspend_on_expiry}

    @classmethod
    def bulk_extend(cls, school, days, reason, target_cohort="School Cohort"):
        """Extend validity for school students and record audit log."""
        students = Student.objects.filter(school=school).select_related('school').select_for_update()
        updated_count = 0

        with transaction.atomic():
            for stu in students:
                today = timezone.localdate(timezone=CallingDurationEngine._school_tz(stu))
                base_date = max(stu.validity_expiry or today, today)
                stu.validity_expiry = base_date + timedelta(days=days)
                stu.save(update_fields=['validity_expiry'])
                updated_count += 1

            ValidityExtensionLog.objects.create(
                school=school,
                target_type=target_cohort,
                days_extended=days,
                reason=reason
            )

        return updated_count


class RechargeService:
    """Apply verified credits using one balance, down to fractions of a paise."""

    @staticmethod
    def balance_units(student):
        # Sixty units per paise allows exact per-second charges at any two-decimal rate.
        return int(student.wallet_balance * 100) * 60 + student.wallet_fraction

    @classmethod
    def available_seconds(cls, student, rate=None):
        rate = student.school.rate_per_minute if rate is None else rate
        paise_per_minute = int(rate * 100)
        return cls.balance_units(student) // paise_per_minute if paise_per_minute > 0 else 0

    @classmethod
    def set_balance(cls, student, units):
        paise, student.wallet_fraction = divmod(units, 60)
        student.wallet_balance = Decimal(paise) / 100
        student.remaining_minutes = cls.available_seconds(student) // 60
        student.save(update_fields=['wallet_balance', 'wallet_fraction', 'remaining_minutes'])

    @classmethod
    def _record_verified_payment(cls, recharge):
        if recharge.payment_reference:
            FinancialTransaction.objects.get_or_create(
                recharge=recharge,
                defaults={
                    'transaction_id': f'TXN-{recharge.recharge_id}',
                    'school': recharge.school, 'franchise_id': recharge.school.franchise_id,
                    'student': recharge.student, 'category': 'Student Recharge',
                    'amount': recharge.amount, 'payment_method': recharge.payment_mode,
                    'gateway_reference': recharge.payment_reference, 'status': 'Successful',
                },
            )

    @classmethod
    @transaction.atomic
    def process_recharge(cls, student, plan=None, amount=None, validity_days=None, plan_type=None,
                         payment_mode="Campus Bursar Desk Ledger", voucher_ref="", payment_reference=None,
                         complimentary=False):
        student = Student.objects.select_for_update().select_related('school').get(pk=student.pk)
        school = student.school
        billing_type = plan_type or (plan.plan_type if plan else student.billing_plan_type)
        if complimentary and (billing_type != 'validity' or payment_reference):
            raise ValueError('Complimentary allocations are available for unpaid validity extensions only.')
        try:
            value = Decimal(str(amount if amount is not None else plan.price if plan else 0))
            if not value.is_finite() or value < 0 or value > Decimal('999999.99') or value != value.quantize(Decimal('0.01')):
                raise ValueError
        except (InvalidOperation, ValueError):
            raise ValueError('Enter a valid recharge amount.') from None
        if payment_reference:
            existing = StudentRecharge.objects.filter(payment_reference=payment_reference).first()
            if existing:
                if (existing.student_id != student.pk or existing.plan_id != getattr(plan, 'pk', None)
                        or existing.amount != value):
                    raise ValueError('Payment reference is already linked to a different recharge.')
                cls._record_verified_payment(existing)
                return existing
        if plan and (plan.status != 'Active' or plan.school_id not in (None, school.pk)
                     or plan.plan_type != billing_type):
            raise ValueError('This plan is unavailable for the student.')
        if plan and value != plan.price:
            raise ValueError('Payment amount does not match the selected plan.')
        if payment_reference and value <= 0:
            raise ValueError('Online payments must have a positive amount.')

        seconds_added = days = 0
        if billing_type == 'pay_per_minute':
            rate = int(school.rate_per_minute * 100)
            units = int(value * 100) * 60
            balance = cls.balance_units(student) + units
            if rate <= 0 or units < rate or balance >= 100000000 * 60:
                raise ValueError('Top-up must buy at least one second and fit in the wallet.')
            seconds_added = balance // rate - cls.available_seconds(student)
            student.billing_plan_type = 'pay_per_minute'
            cls.set_balance(student, balance)
            student.save(update_fields=['billing_plan_type'])
        elif billing_type == 'validity':
            try:
                days = int(plan.validity_days if plan else validity_days or school.default_validity_days)
            except (TypeError, ValueError):
                raise ValueError('Enter a valid plan duration.') from None
            if not 1 <= days <= 365:
                raise ValueError('Validity must be between 1 and 365 days.')
            today = timezone.localdate(timezone=CallingDurationEngine._school_tz(student))
            base = max(student.validity_expiry or today - timedelta(days=1), today - timedelta(days=1))
            student.validity_expiry = base + timedelta(days=days)
            student.billing_plan_type = 'validity'
            student.save(update_fields=['validity_expiry', 'billing_plan_type'])
        else:
            raise ValueError('Unsupported billing type.')

        recharge_id = f"RCG-{uuid.uuid4().hex.upper()}"
        recharge = StudentRecharge.objects.create(
            recharge_id=recharge_id, student=student, school=school, plan=plan, plan_type=billing_type,
            plan_name_cache=plan.name if plan else (
                f'Validity Plan ({days} days)' if days else 'Pay-Per-Minute Top-Up'
            ),
            amount=0 if complimentary else value, minutes_added=seconds_added // 60, seconds_added=seconds_added,
            validity_days_added=days, payment_mode=payment_mode, voucher_ref=voucher_ref or recharge_id,
            payment_reference=payment_reference,
        )
        cls._record_verified_payment(recharge)
        return recharge


def validity_deadline(student):
    if student.validity_expiry:
        return datetime.combine(student.validity_expiry + timedelta(days=1), time.min,
                                tzinfo=CallingDurationEngine._school_tz(student))
    return None


def effective_billing_type(student, now=None):
    """
    A student may hold both a Validity plan (expirable) and Pay-Per-Minute credit (never expires).
    - If pay-per-minute is preferred and wallet > 0, use pay_per_minute.
    - Otherwise if validity is active, use validity.
    - Otherwise if wallet > 0 (even with expired validity), fall back to pay_per_minute.
    """
    now = now or timezone.now()
    expiry = validity_deadline(student)
    validity_active = expiry is not None and expiry > now
    has_wallet = RechargeService.available_seconds(student) > 0
    preferred = getattr(student, 'billing_plan_type', 'validity') or 'validity'
    if preferred == 'pay_per_minute' and has_wallet:
        return 'pay_per_minute'
    if validity_active:
        return 'validity'
    if has_wallet:
        return 'pay_per_minute'
    return preferred


class CallAuthorizationEngine:
    """Validates student status, session token, validity, whitelist, schedule, frequency, and duration."""
    @classmethod
    def authorize_call(cls, student_code_or_obj, dialed_number, session_token=None, enforce_session=False):
        if isinstance(student_code_or_obj, Student):
            student = student_code_or_obj
        else:
            student = Student.objects.filter(
                Q(code=student_code_or_obj) | Q(calling_code=student_code_or_obj)
            ).select_related('school').first()

        if not student:
            return False, 0, "Student authentication failed: Invalid calling code."

        if enforce_session:
            if not session_token or not student.active_session_token or student.active_session_token != session_token:
                return False, 0, "Session expired: Student must log in again to make a call."

        if student.status != 'Active' or student.code_status != 'Active' or student.school.status != 'Active':
            return False, 0, "Access denied: Student account is suspended or inactive. Contact school admin."

        school = student.school
        billing_type = effective_billing_type(student)
        frequency_type = getattr(school, 'calling_frequency_type', 'daily') if school else 'daily'

        if billing_type == 'validity':
            expiry = validity_deadline(student)
            if expiry is None or expiry <= timezone.now():
                return False, 0, "No active validity plan. Recharge required."
        elif RechargeService.available_seconds(student) <= 0:
            return False, 0, "Balance exhausted. Recharge required."

        # Guardian whitelist check
        clean_dialed = "".join(filter(str.isdigit, str(dialed_number)))
        authorized_numbers = []
        if student.primary_phone:
            authorized_numbers.append("".join(filter(str.isdigit, student.primary_phone)))
        if student.secondary_phone:
            authorized_numbers.append("".join(filter(str.isdigit, student.secondary_phone)))

        for g in student.guardian_contacts.filter(status='Active'):
            if g.father_phone:
                authorized_numbers.append("".join(filter(str.isdigit, g.father_phone)))
            if g.mother_phone:
                authorized_numbers.append("".join(filter(str.isdigit, g.mother_phone)))
            if g.emergency_phone:
                authorized_numbers.append("".join(filter(str.isdigit, g.emergency_phone)))

        is_whitelisted = False
        for auth_num in authorized_numbers:
            equivalent_indian_number = (
                school.country == 'India' and len(clean_dialed) in (10, 12) and len(auth_num) in (10, 12)
                and clean_dialed[-10:] == auth_num[-10:]
                and (len(clean_dialed) == 10 or clean_dialed.startswith('91'))
                and (len(auth_num) == 10 or auth_num.startswith('91'))
            )
            if len(clean_dialed) >= 10 and (clean_dialed == auth_num or equivalent_indian_number):
                is_whitelisted = True
                break

        if not is_whitelisted:
            return False, 0, f"Unauthorized number: Dialing {dialed_number} is rejected by parent whitelist policy."

        # Calling schedule window check
        allowed_in_sched, sched_reason, window_type = CallingScheduleEngine.is_call_allowed(student)
        if not allowed_in_sched:
            return False, 0, f"Time restriction: {sched_reason}"

        # Calling Frequency & Duration Limits
        dur_limits = CallingDurationEngine.resolve_limits(student)
        if frequency_type == 'weekly':
            if dur_limits['weekly_calls_remaining'] <= 0:
                return False, 0, f"Weekly calling limit reached ({dur_limits['weekly_call_limit']} call(s)/week allowed)."
        else:
            if dur_limits['daily_remaining_seconds'] <= 0:
                return False, 0, f"Daily calling limit reached ({dur_limits['effective_daily_cap']} mins/day). Calling resumes tomorrow."

        seconds = dur_limits['effective_call_seconds']
        if seconds <= 0:
            return False, 0, "No calling time remaining."
        return True, seconds, "Call authorized."


class CallSessionManager:
    """Reserve a single attempt, enforce its deadline, and settle it once."""

    @staticmethod
    def policy_deadline(student, now, seconds):
        zone = CallingDurationEngine._school_tz(student)
        local = now.astimezone(zone)
        school = student.school
        midnight = datetime.combine(local.date() + timedelta(days=1), time.min, tzinfo=zone)
        horizon = now + timedelta(seconds=seconds + 60)
        deadlines = [horizon]
        if school.calling_frequency_type == 'daily' or local.weekday() == 6:
            deadlines.append(midnight)
        if effective_billing_type(student, now) == 'validity':
            deadlines.append(validity_deadline(student))

        # Re-evaluate the schedule at transitions the call could reach.
        windows = CallingScheduleRule.objects.filter(is_active=True).filter(
            Q(school=school) | Q(school__isnull=True, franchise_id=school.franchise_id)
            | Q(school__isnull=True, franchise__isnull=True)
        ).values_list('start_time', 'end_time')
        edges = {time(17), time(21)}
        for start, end in windows:
            edges.update((start, end))
        for window in StudentScheduleException.objects.filter(
            student=student, valid_until__gte=local.date()
        ).values_list('allowed_window', flat=True):
            for hour, minute in re.findall(r'(\d{1,2}):(\d{2})', window):
                if int(hour) < 24 and int(minute) < 60:
                    edges.add(time(int(hour), int(minute)))
        for edge in sorted(edges):
            for day in (local.date(), local.date() + timedelta(days=1)):
                candidate = datetime.combine(day, edge, tzinfo=zone)
                if now < candidate < min(deadlines) and not CallingScheduleEngine.is_call_allowed(student, candidate)[0]:
                    deadlines.append(candidate)
        if now < midnight < min(deadlines) and not CallingScheduleEngine.is_call_allowed(student, midnight)[0]:
            deadlines.append(midnight)
        return min(deadlines)

    @staticmethod
    def open_calls(student, now):
        pending = CallingSession.objects.filter(student=student, ended_at__isnull=True)
        pending.filter(connected_at__isnull=True, start_by__lte=now).update(ended_at=now)
        return pending

    @classmethod
    @transaction.atomic
    def initiate_session(cls, student_code, dialed_number, device_id, session_token):
        student = Student.objects.select_for_update().select_related('school').filter(
            Q(code=student_code) | Q(calling_code=student_code)
        ).first() if student_code else None
        now = timezone.now()
        if (not student or not session_token or student.active_session_token != session_token
                or student.session_device_id != device_id or not student.session_started_at
                or student.session_started_at <= now - timedelta(minutes=15)):
            return {"authorized": False, "reason": "Session expired: sign in again."}
        device = KioskDevice.objects.filter(device_id=device_id, school_id=student.school_id).first()
        from .device_access import device_eligibility

        if device_eligibility(device, student):
            return {"authorized": False, "reason": "Session expired: device eligibility changed."}
        if cls.open_calls(student, now).exists():
            return {"authorized": False, "reason": "A call is already in progress."}
        if PlatformSetting.get_settings().maintenance_mode:
            return {"authorized": False, "reason": "Calling is temporarily unavailable."}
        digits = ''.join(filter(str.isdigit, dialed_number))
        if not 10 <= len(digits) <= 15:
            return {"authorized": False, "reason": "Invalid destination number."}
        authorized, seconds, reason = CallAuthorizationEngine.authorize_call(student, digits)
        if not authorized:
            return {"authorized": False, "reason": reason}

        deadline = cls.policy_deadline(student, now, seconds)
        seconds = min(seconds, int((deadline - now).total_seconds()))
        if seconds <= 0:
            return {"authorized": False, "reason": "The calling window has closed."}
        destination = f'+{digits}' if dialed_number.startswith('+') else digits
        session = CallingSession.objects.create(
            student=student, school=student.school, device_id=device_id, destination=destination,
            billing_type=effective_billing_type(student, now), rate=student.school.rate_per_minute,
            allowed_seconds=seconds, start_by=min(deadline, now + timedelta(seconds=60)), policy_deadline=deadline,
        )
        return {
            "authorized": True, "call_id": str(session.call_id), "max_seconds": seconds,
            "start_by": session.start_by.isoformat(), "destination": destination,
            "billing_plan_type": session.billing_type, "calling_frequency_type": student.school.calling_frequency_type,
        }

    @staticmethod
    def _check_pending_device(session):
        from .device_access import device_eligibility

        device = KioskDevice.objects.select_related('school').filter(device_id=session.device_id).first()
        if (
            not device or not device.api_token_digest or device.school_id != session.school_id
            or session.student.status != 'Active' or session.student.code_status != 'Active'
            or device_eligibility(device, session.student)
        ):
            raise ValueError('Device or account can no longer place this call.')

    @classmethod
    @transaction.atomic
    def prepare(cls, call_id, gateway_reference):
        session = CallingSession.objects.select_for_update().get(call_id=call_id)
        now = timezone.now()
        if session.ended_at or session.connected_at or now >= session.start_by:
            raise ValueError('Call authorization has expired.')
        cls._check_pending_device(session)
        if session.gateway_reference and session.gateway_reference != gateway_reference:
            raise ValueError('Call authorization was already claimed.')
        if not session.gateway_reference:
            session.gateway_reference = gateway_reference
            session.save(update_fields=['gateway_reference'])
        return session

    @classmethod
    @transaction.atomic
    def connect(cls, call_id, gateway_reference):
        session = CallingSession.objects.select_for_update().get(call_id=call_id)
        now = timezone.now()
        if session.gateway_reference != gateway_reference:
            raise ValueError('Call authorization belongs to a different gateway reference.')
        if session.ended_at or (not session.connected_at and now >= session.start_by):
            raise ValueError('Call authorization has expired.')
        if not session.connected_at:
            cls._check_pending_device(session)
            session.connected_at = now
            session.disconnect_at = min(session.policy_deadline, now + timedelta(seconds=session.allowed_seconds))
            session.save(update_fields=['connected_at', 'disconnect_at'])
        seconds = int((session.disconnect_at - now).total_seconds())
        if seconds <= 0:
            raise ValueError('The call deadline has passed.')
        return session, seconds

    @classmethod
    @transaction.atomic
    def terminate_session(cls, call_id, gateway_reference, duration_seconds, reason):
        # Use the same lock order as authorization and recharge.
        session = CallingSession.objects.get(call_id=call_id)
        student = Student.objects.select_for_update().select_related('school').get(pk=session.student_id)
        session = CallingSession.objects.select_for_update().get(pk=session.pk)
        if session.gateway_reference != gateway_reference:
            raise ValueError('Call authorization belongs to a different gateway reference.')
        if not session.ended_at:
            now = timezone.now()
            start = session.connected_at
            permitted = int((min(now, session.disconnect_at) - start).total_seconds()) if start else 0
            if duration_seconds > 0 and not start:
                raise ValueError('No connection event exists for this call.')
            seconds = min(duration_seconds, max(0, permitted))
            if session.billing_type == 'pay_per_minute' and seconds:
                units = seconds * int(session.rate * 100)
                previous = student.wallet_balance
                balance = RechargeService.balance_units(student)
                RechargeService.set_balance(student, max(0, balance - units))
                session.charged_amount = previous - student.wallet_balance
            session.duration_seconds = seconds
            session.ended_at = now
            session.save(update_fields=['duration_seconds', 'ended_at', 'charged_amount'])
            CallRecord.objects.create(
                call_id=str(session.call_id), school_id=session.school_id, student=student,
                destination_number=session.destination, device_id=session.device_id,
                start_time=start or now, end_time=start + timedelta(seconds=seconds) if start else now,
                duration_seconds=seconds, minutes_deducted=math.ceil(seconds / 60),
                call_status='Completed' if start else ('Busy' if reason == 'Busy' else 'No Answer'),
                call_type='Mother' if session.destination.endswith(student.secondary_phone[-10:])
                and student.secondary_phone else 'Guardian',
            )
        remaining = RechargeService.available_seconds(student) if session.billing_type == 'pay_per_minute' else None
        return {
            "status": "success", "call_id": str(session.call_id), "duration_seconds": session.duration_seconds,
            "minutes_deducted": round(session.duration_seconds / 60, 2) if remaining is not None else 0,
            "amount_deducted": float(session.charged_amount), "remaining_seconds": remaining,
            "remaining_minutes": round(remaining / 60, 2) if remaining is not None else student.remaining_minutes,
            "wallet_balance": float(student.wallet_balance), "session_expired": False,
            "require_reauth": False, "redirect_to": None,
        }
