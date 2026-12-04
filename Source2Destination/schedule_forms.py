from django import forms
from .models import CallingScheduleRule, AcademicClass

DAYS = [(day, day) for day in ('MON', 'TUE', 'WED', 'THU', 'FRI', 'SAT', 'SUN')]


class ScheduleRuleForm(forms.ModelForm):
    days_of_week = forms.MultipleChoiceField(choices=DAYS, widget=forms.CheckboxSelectMultiple)

    class Meta:
        model = CallingScheduleRule
        fields = ['name', 'academic_class', 'days_of_week', 'start_time', 'end_time', 'policy_type', 'is_active']
        widgets = {
            'start_time': forms.TimeInput(format='%H:%M', attrs={'type': 'time'}),
            'end_time': forms.TimeInput(format='%H:%M', attrs={'type': 'time'}),
        }

    def __init__(self, *args, school=None, **kwargs):
        instance = kwargs.get('instance')
        if instance and instance.pk:
            kwargs.setdefault('auto_id', f'rule_{instance.pk}_%s')
        super().__init__(*args, **kwargs)
        if self.instance.pk:
            self.initial['days_of_week'] = expand_days(self.instance.days_of_week)
        else:
            self.initial['days_of_week'] = [day for day, _ in DAYS]

        target_school = school or (self.instance.school if self.instance.pk else None)
        if target_school is not None:
            self.fields['academic_class'].queryset = AcademicClass.objects.filter(school=target_school, status='Active').order_by('name')
            self.fields['academic_class'].empty_label = 'All Classes (School-Wide)'
            self.fields['academic_class'].required = False
            self.fields['academic_class'].widget.attrs['class'] = 's2d-select'
        else:
            self.fields.pop('academic_class', None)

        for name in ('name', 'start_time', 'end_time', 'policy_type'):
            self.fields[name].widget.attrs['class'] = 's2d-input'

    def clean_days_of_week(self):
        return ','.join(self.cleaned_data['days_of_week'])

    def clean(self):
        data = super().clean()
        if data.get('start_time') == data.get('end_time') and data.get('start_time') is not None:
            raise forms.ValidationError('Start and end times must differ. Overnight windows are supported.')
        return data


def expand_days(value):
    days = [d.strip().upper() for d in value.split(',')]
    if 'ALL' in days:
        return [d for d, _ in DAYS]
    if 'MON-FRI' in days:
        days = [d for d in days if d != 'MON-FRI'] + [d for d, _ in DAYS[:5]]
    return days


def schedule_context(school, form=None, franchise=None):
    if school is not None:
        rules = list(CallingScheduleRule.objects.filter(school=school).select_related('academic_class').order_by('start_time', 'pk'))
        active_own = [r for r in rules if r.is_active]
        inherited = not active_own
        if inherited:
            if school.franchise:
                fr_rules = list(CallingScheduleRule.objects.filter(franchise=school.franchise, school__isnull=True, is_active=True))
                effective = fr_rules if fr_rules else list(CallingScheduleRule.objects.filter(school__isnull=True, franchise__isnull=True, is_active=True))
            else:
                effective = list(CallingScheduleRule.objects.filter(school__isnull=True, franchise__isnull=True, is_active=True))
        else:
            effective = active_own
    elif franchise is not None:
        rules = list(CallingScheduleRule.objects.filter(franchise=franchise, school__isnull=True).order_by('start_time', 'pk'))
        active_own = [r for r in rules if r.is_active]
        inherited = not active_own
        effective = list(CallingScheduleRule.objects.filter(school__isnull=True, franchise__isnull=True, is_active=True)) if inherited else active_own
    else:
        rules = list(CallingScheduleRule.objects.filter(school__isnull=True, franchise__isnull=True).order_by('start_time', 'pk'))
        inherited = False
        effective = [r for r in rules if r.is_active]

    rows = []
    for rule in effective:
        days = expand_days(rule.days_of_week)
        rows.append({'rule': rule, 'cells': [rule.policy_type if day in days else '' for day, _ in DAYS]})
    return {
        'rule_editors': [(rule, ScheduleRuleForm(instance=rule, school=school)) for rule in rules],
        'schedule_rules': rules,
        'schedule_rows': rows,
        'schedule_days': [d for d, _ in DAYS],
        'schedule_form': form if form is not None else ScheduleRuleForm(school=school),
        'inherited': inherited,
    }
