from decimal import Decimal

from django import forms

from .models import RechargePlan, School


class SchoolCallingPolicyForm(forms.ModelForm):
    daily_duration_cap = forms.TypedChoiceField(
        label='Daily calling limit',
        choices=[(minutes, f'{minutes} minutes per day') for minutes in (5, 10, 15)],
        coerce=int,
    )
    weekly_max_call_duration = forms.IntegerField(label='Weekly plan maximum call (minutes)', min_value=1)
    default_validity_days = forms.IntegerField(label='Plan validity (days)', min_value=1, max_value=365)
    rate_per_minute = forms.DecimalField(
        label='Rate per minute (₹)', min_value=Decimal('0.01'), max_digits=6, decimal_places=2,
    )

    class Meta:
        model = School
        fields = (
            'calling_frequency_type', 'daily_duration_cap', 'weekly_call_limit',
            'weekly_max_call_duration', 'billing_plan_type', 'default_validity_days', 'rate_per_minute',
        )

    def __init__(self, *args, ceiling, readonly=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.ceiling = ceiling
        if self.initial.get('daily_duration_cap') not in (5, 10, 15):
            self.initial['daily_duration_cap'] = 15
        for field in self.fields.values():
            field.disabled = readonly
            field.widget.attrs['class'] = 's2d-select' if isinstance(field.widget, forms.Select) else 's2d-input'

    def clean_weekly_max_call_duration(self):
        value = self.cleaned_data['weekly_max_call_duration']
        if value > self.ceiling and self.cleaned_data.get('calling_frequency_type') == 'weekly':
            raise forms.ValidationError(f'The school limit cannot exceed {self.ceiling} minutes per call.')
        return value

    def save(self, commit=True):
        policy = super().save(commit=False)
        policy.auto_cutoff_minutes = 5
        if commit:
            policy.save(update_fields=[*self.Meta.fields, 'auto_cutoff_minutes'])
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
        school, plan_type = data.get('school'), data.get('plan_type')
        if school and plan_type and school.billing_plan_type != plan_type:
            self.add_error('school', 'Select a school using this billing type.')
        if plan_type == 'validity' and data.get('validity_days') is None:
            self.add_error('validity_days', 'Set the validity period for this plan.')
        return data
