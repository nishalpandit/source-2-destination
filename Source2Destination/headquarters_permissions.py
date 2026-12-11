from dataclasses import dataclass


@dataclass(frozen=True)
class HeadquartersModule:
    key: str
    label: str
    path: str
    model: str
    writable: bool = True

    def permission(self, write=False):
        return f'{"change" if write else "view"}_{self.model}'


HEADQUARTERS_MODULES = (
    HeadquartersModule('schools', 'School Management', 'schools/list.html', 'school'),
    HeadquartersModule('franchises', 'Franchise Partners', 'franchises/list.html', 'franchise'),
    HeadquartersModule('school-admins', 'School Administrators', 'school-admins/list.html', 'schooladminprofile'),
    HeadquartersModule('calling-duration', 'Calling Policies and Duration', 'calling-duration/index.html', 'globaldurationrule'),
    HeadquartersModule('calling-schedules', 'Calling Schedules', 'calling-schedules/index.html', 'callingschedulerule'),
    HeadquartersModule('validity', 'Student Validity', 'validity/overview.html', 'globalvalidityrule'),
    HeadquartersModule('recharges', 'Plans and Recharges', 'recharges/overview.html', 'rechargeplan'),
    HeadquartersModule('devices', 'Device Fleet', 'devices/list.html', 'kioskdevice'),
    HeadquartersModule('subscriptions', 'Subscriptions', 'subscriptions/overview.html', 'campussubscription'),
    HeadquartersModule('payments', 'Payments and Ledger', 'payments/overview.html', 'financialtransaction', False),
    HeadquartersModule('call-history', 'Call History', 'call-history/index.html', 'callrecord', False),
    HeadquartersModule('reports', 'School Reports', 'reports/index.html', 'student', False),
    HeadquartersModule('settings', 'Platform Settings', 'settings/general.html', 'platformsetting'),
    HeadquartersModule('audit', 'Audit Activity Log', 'settings/audit-logs.html', 'systemauditlog', False),
)
MODULE_BY_KEY = {module.key: module for module in HEADQUARTERS_MODULES}


def can_access_headquarters_module(user, key, write=False):
    if user.is_superuser:
        return True
    module = MODULE_BY_KEY.get(key)
    if not module or (write and not module.writable):
        return False
    namespace = 'Source2Destination.'
    return user.has_perm(namespace + module.permission(write)) or (
        not write and module.writable and user.has_perm(namespace + module.permission(True))
    )
