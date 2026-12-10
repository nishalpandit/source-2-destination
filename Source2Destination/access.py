"""Role and record scopes shared by the portals and APIs."""

from django.http import Http404

from .models import Franchise, School, SchoolAdminProfile


def headquarters_user(user):
    return bool(user and user.is_authenticated and user.is_active and (user.is_superuser or user.is_staff))


def active_school_profile(user):
    if user and user.is_authenticated and user.is_active:
        return SchoolAdminProfile.objects.select_related('school').filter(
            user=user, status='Active', school__status='Active',
        ).first()
    return None


def active_franchise(user):
    if user and user.is_authenticated and user.is_active:
        return Franchise.objects.filter(user=user, status='Active').first()
    return None


def accessible_schools(user):
    if headquarters_user(user):
        return School.objects.all()
    profile = active_school_profile(user)
    if profile:
        return School.objects.filter(pk=profile.school_id)
    franchise = active_franchise(user)
    return School.objects.filter(franchise=franchise) if franchise else School.objects.none()


def scoped_record(queryset, identifier, *code_fields):
    """Resolve only within the supplied scope, preferring a visible code to a PK."""
    key = str(identifier or '').strip()
    if key:
        for field in code_fields or ('code',):
            record = queryset.filter(**{field: key}).first()
            if record is not None:
                return record
        if key.isascii() and key.isdecimal() and len(key) <= 18:
            record = queryset.filter(pk=int(key)).first()
            if record is not None:
                return record
    raise Http404('Record not found.')
