from django.contrib.auth.password_validation import validate_password
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError


def validate_portal_password(password, user):
    if len(password) < 12:
        raise ValidationError('Enter a password with at least 12 characters.')
    validate_password(password, user=user)


def save_school_admin_login(user, username, password, email):
    """Create or update only the school login already attached to the profile."""
    if user is not None and (user.is_staff or user.is_superuser or hasattr(user, 'franchise_partner')):
        raise ValidationError('This login belongs to a different portal.')
    existing = User.objects.filter(username__iexact=username)
    if user is not None:
        existing = existing.exclude(pk=user.pk)
    if existing.exists():
        raise ValidationError('That username is already assigned. Choose a new username.')
    account = user or User()
    account._meta.get_field('username').clean(username, account)
    account.username = username
    account.email = email
    if password or user is None:
        validate_portal_password(password, account)
        account.set_password(password)
    account.save()
    return account
