from decimal import Decimal

from django import forms

from .models import RechargePlan, School, Student


class SchoolCallingPolicyForm(forms.ModelForm):
    daily_duration_cap = forms.IntegerField(label='Daily calling limit (minutes/day)', min_value=1)
    weekly_call_limit = forms.IntegerField(label='Weekly call limit (calls/week)', min_value=1)
    weekly_max_call_duration = forms.IntegerField(label='Weekly plan maximum call (minutes)', min_value=1)
    default_validity_days = forms.IntegerField(label='Plan validity (days)', min_value=1, max_value=365)
    rate_per_minute = forms.DecimalField(
        label='Rate per minute (₹)', min_value=Decimal('0.01'), max_digits=6, decimal_places=2,
    )

    class Meta:
        model = School
        fields = (
            'calling_frequency_type', 'daily_duration_cap', 'weekly_call_limit',
            'weekly_max_call_duration', 'default_validity_days', 'rate_per_minute',
        )

    def __init__(self, *args, ceiling=None, daily_ceiling=None, readonly=False, enforce_ceiling=True, **kwargs):
        super().__init__(*args, **kwargs)
        self.ceiling = ceiling
        self.daily_ceiling = daily_ceiling
        self.enforce_ceiling = enforce_ceiling
        self._previous_daily_cap = self.instance.daily_duration_cap if self.instance.pk else None
        for field in self.fields.values():
            field.disabled = readonly
            field.widget.attrs['class'] = 's2d-select' if isinstance(field.widget, forms.Select) else 's2d-input'

    def clean_daily_duration_cap(self):
        value = self.cleaned_data['daily_duration_cap']
        if (self.enforce_ceiling and self.daily_ceiling is not None and value > self.daily_ceiling
                and self.cleaned_data.get('calling_frequency_type') == 'daily'):
            raise forms.ValidationError(f'The daily calling limit cannot exceed {self.daily_ceiling} minutes per day.')
        return value

    def clean_weekly_max_call_duration(self):
        value = self.cleaned_data['weekly_max_call_duration']
        if (self.enforce_ceiling and self.ceiling is not None and value > self.ceiling
                and self.cleaned_data.get('calling_frequency_type') == 'weekly'):
            raise forms.ValidationError(f'The school limit cannot exceed {self.ceiling} minutes per call.')
        return value

    def save(self, commit=True):
        policy = super().save(commit=False)
        policy.auto_cutoff_minutes = 5
        if commit:
            policy.save(update_fields=[*self.Meta.fields, 'auto_cutoff_minutes'])
            if (policy.pk and self._previous_daily_cap is not None
                    and policy.daily_duration_cap != self._previous_daily_cap
                    and policy.calling_frequency_type == 'daily'):
                Student.objects.filter(
                    school=policy, daily_limit_min=self._previous_daily_cap,
                ).update(daily_limit_min=policy.daily_duration_cap)
        return policy


class RechargePlanForm(forms.ModelForm):
    price = forms.DecimalField(label='Price (₹)', min_value=Decimal('0.01'), max_digits=8, decimal_places=2)
    validity_days = forms.IntegerField(label='Validity (days)', required=False, min_value=1, max_value=365)

    class Meta:
        model = RechargePlan
        fields = ('name', 'plan_type', 'school', 'price', 'validity_days', 'status')

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['school'].empty_label = 'All eligible schools'
        if not self.instance.pk:
            self.initial.update(price=Decimal('100.00'), validity_days=30)
        elif self.instance.plan_type == 'pay_per_minute':
            self.initial['validity_days'] = None
        for field in self.fields.values():
            field.widget.attrs['class'] = 's2d-select' if isinstance(field.widget, forms.Select) else 's2d-input'

    def clean(self):
        data = super().clean()
        plan_type = data.get('plan_type')
        if plan_type == 'validity' and data.get('validity_days') is None:
            self.add_error('validity_days', 'Set the validity period for this plan.')
        return data
