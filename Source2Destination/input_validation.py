from datetime import date

from django import forms
from django.core.exceptions import ValidationError
from django.http import HttpResponseBadRequest


def read_integer(value, label, minimum=0, maximum=2_147_483_647):
    error = f'{label} must be a whole number between {minimum:,} and {maximum:,}.'
    if type(value) not in (str, int):
        raise ValidationError(error)
    try:
        number = int(value)
    except ValueError as exc:
        raise ValidationError(error) from exc
    if not minimum <= number <= maximum:
        raise ValidationError(error)
    return number


def read_date(value, label, *, required=False):
    if not value and not required:
        return None
    try:
        parsed = date.fromisoformat(value)
        if value != parsed.isoformat():
            raise ValueError('Expected an ISO calendar date.')
        return parsed
    except (TypeError, ValueError) as exc:
        raise ValidationError(f'{label} must be a valid date in YYYY-MM-DD format.') from exc


def read_decimal(value, label, *, max_digits, maximum=None):
    field = forms.DecimalField(min_value=0, max_value=maximum, max_digits=max_digits, decimal_places=2)
    try:
        return field.clean(value)
    except ValidationError as exc:
        raise ValidationError(f'{label}: {exc.messages[0]}') from exc


def invalid_form(error):
    return HttpResponseBadRequest(error.messages[0], content_type='text/plain; charset=utf-8')
