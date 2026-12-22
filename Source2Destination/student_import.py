"""Preview and commit scoped student spreadsheet imports."""

import csv
import io
import re
import uuid
from datetime import date, datetime, timedelta
from pathlib import Path
from zipfile import BadZipFile, ZipFile

from django.db import transaction
from django.http import HttpResponse, HttpResponseBadRequest
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from openpyxl import load_workbook
from openpyxl.utils.exceptions import InvalidFileException

from .access import scoped_record
from .models import AcademicClass, ClassSection, Guardian, Student, StudentImportDraft
from .student_codes import SchoolCapacityReached, create_student_with_code

MAX_FILE = 2 * 1024 * 1024
MAX_EXPANDED = 20 * 1024 * 1024
MAX_ROWS = 1000
MAX_COLUMNS = 32

HEADER_ALIASES = {
    'name': ('student_full_name', 'student_name', 'name'),
    'phone': ('father_authorized_phone', 'primary_phone', 'phone'),
    'school': ('school_code', 'school'),
    'class_name': ('class_grade', 'class_name', 'class'),
    'section': ('section',),
    'guardian': ('guardian_name', 'guardian'),
    'relation': ('relation',),
    'gender': ('gender',),
    'hostel': ('hostel_wing',),
    'dob': ('date_of_birth',),
}


def _xlsx_values(data):
    with ZipFile(io.BytesIO(data)) as archive:
        if sum(part.file_size for part in archive.infolist()) > MAX_EXPANDED:
            raise ValueError('The workbook expands beyond the supported size.')
    book = load_workbook(io.BytesIO(data), read_only=True, data_only=False, keep_links=False)
    try:
        sheet = book.active
        if sheet is None:
            raise ValueError('The workbook contains no active sheet.')
        if (sheet.max_row or 0) > MAX_ROWS + 1 or (sheet.max_column or 0) > MAX_COLUMNS:
            raise ValueError(f'Use at most {MAX_ROWS} data rows and {MAX_COLUMNS} columns.')
        for cells in sheet.iter_rows():
            # Formula results are not authoritative roster values.
            yield [cell.value if cell.data_type != 'f' else None for cell in cells]
    finally:
        book.close()


def read_spreadsheet(file):
    data = file.read(MAX_FILE + 1)
    if not data or len(data) > MAX_FILE:
        raise ValueError('Choose a nonempty spreadsheet no larger than 2 MB.')
    extension = Path(file.name).suffix.lower()
    if extension == '.xlsx':
        values = _xlsx_values(data)
    elif extension == '.csv':
        values = csv.reader(io.StringIO(data.decode('utf-8-sig')), strict=True)
    else:
        raise ValueError('Choose an .xlsx workbook or UTF-8 .csv file.')

    columns = [re.sub(r'\s+', '_', str(value or '').strip().lower()) for value in next(values, [])]
    if len(columns) > MAX_COLUMNS:
        raise ValueError(f'Use at most {MAX_COLUMNS} columns.')
    positions = {
        field: next((columns.index(alias) for alias in aliases if alias in columns), None)
        for field, aliases in HEADER_ALIASES.items()
    }
    if positions['name'] is None or positions['phone'] is None:
        raise ValueError('Required columns: student_full_name and father_authorized_phone.')

    for number, values_in_row in enumerate(values, start=2):
        if number > MAX_ROWS + 1 or len(values_in_row) > MAX_COLUMNS:
            raise ValueError(f'Use at most {MAX_ROWS} data rows and {MAX_COLUMNS} columns.')
        row = {
            field: values_in_row[index] if index is not None and index < len(values_in_row) else None
            for field, index in positions.items()
        }
        if any(value is not None and str(value).strip() for value in row.values()):
            yield number, row


def _phone_key(phone):
    return ''.join(c for c in phone if c in '0123456789')


def _validate_row(values, schools, default_school, class_names, section_names):
    school_code = str(values['school'] or '').strip().casefold()
    school = schools.get(school_code) if school_code else default_school
    if school is None:
        raise ValueError('Select an assigned school or enter its school code.')

    raw_dob = values['dob']
    if isinstance(raw_dob, datetime):
        raw_dob = raw_dob.date()
    if raw_dob and not isinstance(raw_dob, date):
        try:
            raw_dob = date.fromisoformat(str(raw_dob).strip())
        except ValueError:
            raise ValueError('Enter date of birth in YYYY-MM-DD format.') from None
    if raw_dob and raw_dob > timezone.localdate():
        raise ValueError('Date of birth cannot be in the future.')

    name = str(values['name'] or '').strip()
    phone = str(values['phone'] or '').strip()
    if not name or len(name) > Student._meta.get_field('name').max_length:
        raise ValueError('Enter a valid student name.')
    if not re.fullmatch(r'\+?[0-9 ()-]{8,24}', phone) or not 10 <= len(_phone_key(phone)) <= 15:
        raise ValueError('Enter a guardian phone number with 10 to 15 digits.')

    class_name = str(values['class_name'] or '').strip()
    section = str(values['section'] or '').strip()
    school_classes = class_names.get(school.pk, {})
    if class_name and school_classes:
        cls = school_classes.get(class_name.casefold())
        if not cls:
            raise ValueError('Class is not active at the selected school.')
        class_name = cls.name
        sections = section_names.get(cls.pk, {})
        if section and sections:
            canonical_name = sections.get(section.casefold())
            if not canonical_name:
                raise ValueError('Section is not active in the selected class.')
            section = canonical_name

    relation = str(values['relation'] or 'Father').strip()
    if relation not in dict(Student._meta.get_field('guardian_relation').choices):
        raise ValueError('Select a supported guardian relationship.')
    gender = str(values['gender'] or 'Other').strip().title()
    if gender not in dict(Student._meta.get_field('gender').choices):
        raise ValueError('Select a supported gender value.')
    result = {
        'school_id': school.pk, 'name': name, 'primary_phone': phone,
        'class_name': class_name or 'Grade 10', 'section': section or 'Section A',
        'guardian_name': str(values['guardian'] or 'Authorized Guardian').strip(),
        'guardian_relation': relation, 'gender': gender,
        'hostel_wing': str(values['hostel'] or 'Boarding Wing').strip(),
        'date_of_birth': raw_dob.isoformat() if raw_dob else None,
    }
    for field in ('class_name', 'section', 'guardian_name', 'hostel_wing'):
        if len(result[field]) > Student._meta.get_field(field).max_length:
            raise ValueError(f'{field.replace("_", " ").title()} is too long.')
    return result


def _student_key(row):
    return row['school_id'], row['name'].casefold(), _phone_key(row['primary_phone'])


def _existing_keys(schools):
    return {
        (school_id, name.casefold(), _phone_key(phone))
        for school_id, name, phone in Student.objects.filter(school_id__in=schools).values_list(
            'school_id', 'name', 'primary_phone'
        )
    }


def create_draft(owner, portal, upload, schools, selected_school):
    schools_by_id = {school.pk: school for school in schools}
    schools_by_code = {school.code.casefold(): school for school in schools_by_id.values()}
    classes = {}
    for cls in AcademicClass.objects.filter(school_id__in=schools_by_id, status='Active'):
        classes.setdefault(cls.school_id, {})[cls.name.casefold()] = cls
    sections = {}
    for cls_id, name in ClassSection.objects.filter(school_id__in=schools_by_id, status='Active').values_list(
        'academic_class_id', 'name'
    ):
        sections.setdefault(cls_id, {})[name.casefold()] = name
    seen = _existing_keys(schools_by_id)
    valid, errors = [], []
    for number, values in read_spreadsheet(upload):
        try:
            row = _validate_row(values, schools_by_code, selected_school, classes, sections)
            key = _student_key(row)
            if key in seen:
                raise ValueError('Duplicate student name and phone in this school.')
        except ValueError as exc:
            errors.append({'row': number, 'reason': str(exc)})
        else:
            seen.add(key)
            valid.append({**row, 'row': number})
    if not valid and not errors:
        raise ValueError('The spreadsheet contains no student rows.')
    StudentImportDraft.objects.filter(owner=owner, expires_at__lte=timezone.now()).delete()
    return StudentImportDraft.objects.create(
        owner=owner, portal=portal, filename=upload.name, rows=valid, errors=errors,
        total_rows=len(valid) + len(errors), expires_at=timezone.now() + timedelta(minutes=30),
    )


@transaction.atomic
def commit_draft(draft, schools):
    draft = StudentImportDraft.objects.select_for_update().get(pk=draft.pk)
    if draft.confirmed_at:
        return
    now = timezone.now()
    if draft.expires_at <= now:
        raise ValueError('The preview has expired. Upload the spreadsheet again.')
    if not StudentImportDraft.objects.filter(pk=draft.pk, confirmed_at__isnull=True).update(confirmed_at=now):
        return
    school_ids = {row['school_id'] for row in draft.rows}
    allowed = {school.pk: school for school in schools.select_for_update().filter(pk__in=school_ids).order_by('pk')}
    seen = _existing_keys(allowed)
    for row in draft.rows:
        school = allowed.get(row['school_id'])
        key = _student_key(row)
        if not school or key in seen:
            reason = 'School access changed after preview.' if not school else 'Duplicate student after preview.'
            draft.errors.append({'row': row['row'], 'reason': reason})
            continue
        values = {field: value for field, value in row.items() if field not in ('row', 'school_id')}
        try:
            student = create_student_with_code(
                code=f'STU-{uuid.uuid4().hex[:12].upper()}', school=school,
                daily_limit_min=school.daily_duration_cap, remaining_minutes=0, **values,
            )
        except SchoolCapacityReached as exc:
            draft.errors.append({'row': row['row'], 'reason': str(exc)})
            continue
        Guardian.objects.create(
            school=school, student=student, code=f'GRD-{student.code}', name=student.guardian_name,
            relation=student.guardian_relation, status='Active',
            father_phone=student.primary_phone if student.guardian_relation != 'Mother' else '',
            mother_phone=student.primary_phone if student.guardian_relation == 'Mother' else '',
            whitelist_status='Authorized (1 Number)',
        )
        seen.add(key)
        draft.imported_count += 1
    draft.rows = []
    draft.save(update_fields=['rows', 'errors', 'imported_count'])


def student_import_page(request, portal, schools, **context):
    """Render a role-scoped upload page using its already authorized school queryset."""
    drafts = StudentImportDraft.objects.filter(owner=request.user, portal=portal, expires_at__gt=timezone.now())
    draft = None
    token = request.POST.get('draft') if request.method == 'POST' else request.GET.get('draft')
    if token:
        try:
            draft = get_object_or_404(drafts, token=uuid.UUID(token))
        except ValueError:
            return HttpResponseBadRequest('Invalid import preview.')
    if draft and request.GET.get('errors') == 'csv' and request.method == 'GET':
        response = HttpResponse(content_type='text/csv; charset=utf-8')
        response['Content-Disposition'] = 'attachment; filename="student-import-errors.csv"'
        writer = csv.writer(response)
        writer.writerow(['Row', 'Reason'])
        writer.writerows((item['row'], item['reason']) for item in draft.errors)
        return response

    error = ''
    if request.method == 'POST':
        try:
            if draft and request.POST.get('action') == 'confirm':
                commit_draft(draft, schools)
            else:
                upload = request.FILES.get('spreadsheet') or request.FILES.get('file')
                if not upload:
                    raise ValueError('Choose a workbook or CSV to preview.')
                selected = request.POST.get('school_id')
                default = scoped_record(schools, selected) if selected else schools.first() if portal == 'school-admin' else None
                draft = create_draft(request.user, portal, upload, schools, default)
            return redirect(f'{request.path}?draft={draft.token}')
        except ValueError as exc:
            error = str(exc)
        except (BadZipFile, InvalidFileException, csv.Error, OSError, KeyError):
            error = 'The file could not be read as a supported workbook or CSV.'
    response = render(request, f'{portal}/bulk-upload/index.html', {
        **context, 'import_schools': schools, 'import_draft': draft, 'import_error': error,
    })
    response['Cache-Control'] = 'no-store'
    return response
