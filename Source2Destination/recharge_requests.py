"""Scope and settle franchise credit requests without treating approval as payment."""

from django.db import transaction
from django.utils import timezone

from .calling_services import RechargeService
from .models import FranchiseRechargeRequest


def _validate_plan(student, plan):
    school = student.school
    if (student.status != 'Active' or school.status != 'Active' or plan.status != 'Active'
            or plan.school_id not in (None, school.pk) or plan.plan_type != school.billing_plan_type):
        raise ValueError('The selected plan is unavailable for this student.')


@transaction.atomic
def submit_request(*, request_id, franchise, student, plan, actor):
    if student.school.franchise_id != franchise.pk:
        raise ValueError('The selected student is outside your franchise.')
    _validate_plan(student, plan)
    item, created = FranchiseRechargeRequest.objects.get_or_create(
        request_id=request_id, defaults={
            'franchise': franchise, 'school': student.school, 'student': student, 'plan': plan,
            'quoted_amount': plan.price, 'requested_by': actor,
        },
    )
    if not created and (item.franchise_id != franchise.pk or item.student_id != student.pk or item.plan_id != plan.pk):
        raise ValueError('This submission was already used. Open a new request.')
    return item


@transaction.atomic
def decide_request(*, request_id, decision, actor):
    item = FranchiseRechargeRequest.objects.select_for_update().get(request_id=request_id)
    if item.status != 'Pending':
        return item
    updated = FranchiseRechargeRequest.objects.filter(pk=item.pk, status='Pending').update(
        status=decision, decided_by=actor, decided_at=timezone.now(),
    )
    if not updated:
        item.refresh_from_db()
        return item
    if decision == 'Approved':
        if (item.student.school_id != item.school_id or item.school.franchise_id != item.franchise_id
                or item.franchise.status != 'Active' or item.quoted_amount != item.plan.price):
            raise ValueError('The school, student, franchise, or plan changed. Request a new quote.')
        _validate_plan(item.student, item.plan)
        item.recharge = RechargeService.process_recharge(
            student=item.student, plan=item.plan, amount=item.quoted_amount,
            payment_mode='Approved Franchise Credit', voucher_ref=str(item.request_id),
        )
        item.save(update_fields=['recharge'])
    item.status = decision
    return item
