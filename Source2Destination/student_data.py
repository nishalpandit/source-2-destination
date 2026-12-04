def directory_rows(students):
    return [{
        'id': s.code, 'code': s.code, 'studentCode': s.calling_code,
        'name': s.name, 'gender': s.gender, 'schoolId': s.school.code,
        'school': s.school.name, 'className': s.class_name, 'section': s.section,
        'hostelWing': s.hostel_wing, 'guardianName': s.guardian_name,
        'guardianRelation': s.guardian_relation, 'primaryPhone': s.primary_phone,
        'remainingMinutes': s.remaining_minutes, 'dailyLimitMin': s.daily_limit_min,
        'validityExpiry': s.validity_expiry.isoformat() if s.validity_expiry else '-',
        'status': s.status,
    } for s in students]
