# Calling plans and recharges implementation plan

Date: 8 December 2026

Implementation status: The Django portals, school policy validation, recharge accounting, and signed call lifecycle endpoints are implemented. Live media cutoff and Home/Login navigation require the kiosk and telephony integration described in `API_DOCUMENTATION.txt`.

## Scope and current state

Replace the old pack model with school-configurable calling policies and two billing options. This document is the implementation plan; the replacement system is not claimed complete.

Verified in the local database: `RechargePlan` has 0 records and `StudentRecharge` has 0 records. Migration `0016_remove_old_plans_and_recharges` is already applied. No additional deletion was necessary. Student balances, validity, call history, and other payment records have not been reset.

Existing code already contains school frequency/billing fields, dual-type plan fields, weekly counting, session-token checks at call initiation, and logout flags at termination. These are a starting point requiring validation and consolidation. Returning a duration or logout flag alone does not prove actual call disconnection or device navigation.

## 1. Final configuration model

Each school selects one calling-frequency policy and one billing type independently. All four combinations must work:

| Frequency | Validity billing | Usage billing |
| --- | --- | --- |
| Daily | Daily allowance plus 5-minute maximum per call and active validity | Daily allowance plus available prepaid balance |
| Weekly | Weekly call count plus configured duration, 5-minute cut-off, and active validity | Weekly call count plus configured duration and available prepaid balance |

Daily policy: choose exactly 5, 10, or 15 minutes per student per school-local day. Track cumulative connected seconds across calls; disconnect when the remaining daily allowance reaches zero.

Weekly policy: choose exactly 1 or 2 connected calls per student per school-local week and a positive maximum duration per call. Proposed week boundary: Monday 00:00 through the following Monday 00:00. Reserve a slot at initiation to prevent simultaneous attempts exceeding the limit; release it if the call never connects.

Validity billing: configure positive validity days and activation price; every call has a maximum of 300 seconds. Earlier daily, weekly, schedule, or expiry restrictions still apply. Do not require or deduct a prepaid minute balance for this type. Expiry must stop authorization and end an ongoing call at the expiry deadline.

Usage billing: default to INR 1 per minute, so INR 100 credits 100 minutes. Consume only actual connected usage and disconnect at zero. Proposed fractional billing: maintain remaining seconds and use decimal accounting so 30 seconds consumes 0.5 minutes / INR 0.50 at INR 1 per minute. Avoid independent wallet and minute counters drifting apart. No expiry on purchased usage unless separately agreed with the client.

Keep published school policies versioned or snapshot their effective limits, billing rate, and entitlement on each call. Editing a policy must not retrospectively change completed-call charges.

## 2. Data and removal of legacy plans

1. Keep the existing empty catalog and recharge ledger; create new plans only through the replacement workflow.
2. Remove legacy pack definitions and sample recharge creation from `seed_schools.py` and `seed_school_admin.py` so seed commands cannot restore old packs.
3. Remove obsolete pack names, demo cards, hard-coded pricing, and fallback recharge rows from all role templates and JavaScript. Empty catalogs must show an honest empty state.
4. Add strict model/form/service validation for daily choices, weekly choices, positive duration/validity, supported billing types, and monetary values. Reject invalid direct API submissions too.
5. Introduce persistent call sessions containing student, school, login session, provider call ID, state, effective policy, allowed seconds, deadlines, and settlement marker. Add unique constraints to prevent duplicate settlement and duplicate payment credit.
6. Plan any conversion of existing student wallets/validity separately: deleting catalog and recharge rows does not remove entitlements. Produce a reconciliation report before changing those balances.
7. For other deployed databases, take a verified backup before applying the existing destructive cleanup migration. Do not add another unconditional deletion migration that could erase newly created replacement records.

## 3. Administrator workflows and permissions

- Super admin: configure policies for each school, create/edit/disable the two plan types, allocate valid plans, and review recharge and call ledgers.
- School admin: manage only their authenticated school's permitted policy settings and recharges. Derive ownership from the admin profile and validate school ownership on every read and write.
- Franchise admin: retain existing authorized scope; limit schools and students to the franchise. Do not introduce additional privileges implicitly.
- Plan selection: return only active plans applicable to the student's school and billing type; enforce the same checks during payment/allocation, not just in dropdowns.
- Replace conflicting legacy duration controls with the new policy editor. Preserve schedules, guardian whitelists, and intentional safety ceilings; show any stricter effective limit explicitly.

Keep super-admin views in `Source2Destination/admin_views.py`, school-admin views in `school_views.py`, and API views in `Api_views.py`. Any franchise work belongs in `franchise-views.py`, with `franchise_views.py` acting only as the compatible import bridge. Shared services belong in `calling_services.py`; shared portal/auth routing stays in `views.py`.

## 4. Call authorization and enforced cut-off

1. Validate an active authenticated student session, school/account status, approved guardian number, calling schedule, selected entitlement, frequency, and remaining usage.
2. Atomically reserve one active call per student and the applicable weekly slot/usage. Recheck limits inside the transaction; reject parallel starts.
3. Calculate the allowed connected seconds as the minimum of applicable per-call duration, daily allowance, prepaid seconds, validity deadline, schedule boundary, and platform safety ceiling.
4. Persist a call-specific ID and policy snapshot before allowing dialing. Use a separate call credential so ending login access does not prevent an authenticated provider completion event.
5. Connect the enforced duration to the actual telephony layer. A backend response containing `max_allowed_seconds` is insufficient: use provider-side time limits/hangup where supported and a device timer as a fallback. The current telephony/device integration must be identified before choosing the mechanism.
6. Authenticate provider events; use trusted connection/end timestamps. Do not accept arbitrary student-submitted duration, call ownership, billing type, or payment success.
7. Settle actual connected seconds once, atomically, on every terminal outcome. Handle duplicate/out-of-order callbacks and failed/no-answer calls without double deduction.
8. Recover abandoned sessions after device crashes, network loss, or missing callbacks, using provider reconciliation and deadlines. Release unused reservations.

## 5. Automatic logout after every call

- Associate each call with the exact login session that initiated it. Prevent that login session from initiating another call once consumed.
- On completed, disconnected, rejected, failed, no-answer, or timed-out attempts, invalidate that session server-side. Do not let a delayed callback invalidate a newer login.
- On every terminal event, the app must clear the student's cached credentials and personal call screen, then navigate to Home/Login. Back navigation must not restore authenticated calling.
- Reject replayed tokens on all protected student endpoints, including call start and any client completion endpoint. Re-login must be required even when the client missed the logout response.
- Preserve device authentication separately from the student's login session.

## 6. API and recharge integration

Consolidate the current call-history POST settlement and `CallSessionManager.terminate_session` into one authoritative settlement service. Preserve existing mobile contracts where safe and document any versioned changes in `API_DOCUMENTATION.txt`.

Expose the effective school policy, billing type, validity expiry, remaining seconds/minutes, remaining weekly calls, daily remaining seconds, and explicit denial reasons. Call start returns a persisted call ID and allowed seconds; completion returns settlement totals and reauthentication flags.

Credit a recharge only after a verified successful payment or authorized administrator allocation. Validate amount, active plan, billing type, and school scope server-side. Use payment references as idempotency keys; pending, failed, or repeated notifications must not credit balances.

## 7. Implementation sequence and acceptance

1. Finish the legacy UI/seed cleanup and confirm empty catalogs on all three role portals and the student recharge API.
2. Add validated policy forms, entitlement/session schema, and migrations without resetting unrelated records.
3. Consolidate authorization, reservations, recharge credit, usage accounting, and settlement services.
4. Connect actual telephony termination and device logout/navigation; update the API handoff.
5. Verify backend permissions, persisted accounting, real portal screens, and a device/provider call before rollout.

Required checks:

- All four frequency/billing combinations and each daily choice; cumulative calls stop at 5/10/15 minutes.
- Weekly allowance of 1/2 connected calls, no-answer slot release, week rollover, and school timezone boundaries.
- Validity calls disconnect at 300 seconds or an earlier applicable limit; expired validity blocks calls.
- INR 100 credits 100 minutes; partial usage is charged according to the agreed rounding rule; exhausted credit disconnects the call.
- Duplicate payment/call events, concurrent starts, low balances, policy edits, missing callbacks, and reconnects preserve correct accounting.
- Every terminal call outcome navigates to Login; stale tokens and back navigation cannot place another call; a fresh login works when policy allows.
- Cross-school/franchise IDs fail server-side; inactive/wrong-type plans cannot be allocated.
- Old pack names do not reappear after seed commands; empty catalogs and recharge histories render correctly.

## Client decisions to finalize before billing release

Proposed defaults above need confirmation for: proportional-second charging versus charging each started minute; connected calls versus attempts counting toward weekly frequency; Monday-based weeks; renewal starting now versus extending existing expiry; and whether administrators may change the INR 1/minute rate. These decisions do not block schema, permission, cleanup, or session-security work.
