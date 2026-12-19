"""
Mobile API — Parent endpoints
==============================
All routes require:  Authorization: Bearer <access_token>   (role: parent)

Endpoint map
────────────
GET /parent/children                          list of linked children
GET /parent/children/<id>                     child profile + quick stats
GET /parent/children/<id>/attendance          attendance history (queryable range)
GET /parent/children/<id>/fees                fee records + installments
GET /parent/children/<id>/grades              exam results (all years)
GET /parent/children/<id>/exams               exams for child's section (±30/60 d);
                                              ?start=&end= → one ≤30-day history window
GET /parent/children/<id>/schedule            weekly class schedule
GET /parent/notifications                     notifications feed (paginated)
GET /parent/children/<id>/transportation/live latest bus location (active trip only)
GET /parent/children/<id>/institute/groups    INSTITUTE: current study groups
                                              + weekly slots (the timetable)
                                              + last-30-day attendance rows and
                                              exam score/max_score (evaluation)
GET /parent/children/<id>/institute/attendance
                                              INSTITUTE: per-lesson attendance,
                                              ?start=&end= ≤31-day window

Institutes (School.is_institute, resolved from the authenticated user's
school — never from the client or from a NULL section_id) additionally get a
study-group branch in /exams and /homework. School accounts run the original
section code paths unchanged.

Security rules
──────────────
• _assert_owns_student() checks the parent_students junction to verify the
  authenticated parent is actually linked to the requested student_id.
• All queries are additionally guarded by school_id equality so an ID-swap
  across schools is impossible.
"""
from datetime import date, timedelta, timezone
from datetime import datetime as _dt

from flask import abort, g, request
from sqlalchemy import and_, select
from sqlalchemy.orm import joinedload

from app.models import (
    db,
    AcademicYear,
    Complaint,
    Employee,
    FeeInstallment,
    FeeRecord,
    Exam,
    ExamResult,
    Homework,
    InstituteAttendanceRecord,
    InstituteAttendanceSession,
    InstituteStudyGroup,
    LeaveRequest,
    Notification,
    NotificationRead,
    Schedule,
    School,
    Section,
    Student,
    StudentAttendance,
    StudentTransport,
    Subject,
    TransportRoute,
    TransportTrip,
    parent_students,
)
from app.services import institute_attendance as inst_att
from app.utils.helpers import save_uploaded_file, delete_uploaded_file
from app.utils.homework_visibility import published_clause, school_local_today
from app.utils.institute_groups import (student_current_enrollments,
                                        student_enrollment_history)
from app.utils.notification_visibility import notification_visible_to

from . import mobile_api_bp
from .utils import jwt_required, role_required, ok, ok_etag, err, photo_url, page_args
from app.utils.student_display_photo import student_display_value


# ─── Ownership guard ──────────────────────────────────────────────────────────

def _assert_owns_student(student_id: int) -> Student:
    """
    Verify the authenticated parent is linked to student_id AND the student
    belongs to the parent's school. Returns the Student or raises 404.
    """
    user = g.mobile_user
    link = db.session.execute(
        select(parent_students.c.student_id).where(
            parent_students.c.user_id    == user.id,
            parent_students.c.student_id == student_id,
        )
    ).first()
    if not link:
        abort(404)

    student = db.session.get(Student, student_id)
    if not student or student.school_id != user.school_id:
        abort(404)
    return student


# ─── Shared serialisers ───────────────────────────────────────────────────────

def _student_brief(s: Student) -> dict:
    return {
        'id':         s.id,
        'student_id': s.student_id,
        'name':       s.full_name,
        'photo':      photo_url(student_display_value(s)),   # display copy, else original
        'gender':     s.gender,
        'section':    s.section.name       if s.section              else None,
        'grade':      s.section.grade.name if s.section and s.section.grade else None,
        'stage':      s.section.grade.stage if s.section and s.section.grade else None,
        'status':     s.status,
    }


def _fmt_time(t) -> str | None:
    return t.strftime('%H:%M') if t else None


# ─── Institute context (School.is_institute only) ────────────────────────────

_OPTS = {'bypass_tenant_scope': True}


def _user_institute() -> School | None:
    """The authenticated user's own School row when it is an institute.

    Resolved from the server-side User.school_id only. A school-type
    institution (NULL / 'school' / unknown institution_type) returns None, so
    every school request keeps its original code path.
    """
    school_id = g.mobile_user.school_id
    if not school_id:
        return None
    # Read only the classification first: a school-type institution (the
    # common case) never needs the full 52-column row here.
    institution_type = (db.session.query(School.institution_type)
                        .filter(School.id == school_id)
                        .execution_options(**_OPTS)
                        .scalar())
    if not School.institution_type_is_institute(institution_type):
        return None
    school = db.session.get(School, school_id, execution_options=_OPTS)
    return school if school is not None and school.is_institute else None


def _current_year_id(school_id: int) -> int | None:
    """The school's active academic year id — the same lookup /homework uses."""
    year = (AcademicYear.query
            .execution_options(**_OPTS)
            .filter_by(school_id=school_id, is_current=True)
            .first())
    return year.id if year else None


def _group_names(school_id: int, group_ids) -> dict:
    """{group_id: name} for many groups in ONE query, pinned to this school."""
    group_ids = {gid for gid in group_ids if gid}
    if not group_ids:
        return {}
    return dict(db.session.query(InstituteStudyGroup.id, InstituteStudyGroup.name)
                .filter(InstituteStudyGroup.school_id == school_id,
                        InstituteStudyGroup.id.in_(group_ids))
                .execution_options(**_OPTS)
                .all())


def _subject_names(school_id: int, subject_ids) -> dict:
    """{subject_id: name} in ONE query. Pinned to the school explicitly;
    bypassing the year criteria keeps a previous year's subject resolvable."""
    subject_ids = {sid for sid in subject_ids if sid}
    if not subject_ids:
        return {}
    return dict(db.session.query(Subject.id, Subject.name)
                .filter(Subject.school_id == school_id,
                        Subject.id.in_(subject_ids))
                .execution_options(**_OPTS)
                .all())


# ─── Children list ────────────────────────────────────────────────────────────

@mobile_api_bp.route('/parent/children', methods=['GET'])
@jwt_required()
@role_required('parent')
def parent_children():
    """Return the list of students linked to the authenticated parent."""
    user     = g.mobile_user
    children = [_student_brief(s) for s in user.children]
    return ok(children=children, count=len(children))


# ─── Child profile ────────────────────────────────────────────────────────────

@mobile_api_bp.route('/parent/children/<int:student_id>', methods=['GET'])
@jwt_required()
@role_required('parent')
def parent_child_profile(student_id):
    """Full child profile with attendance snapshot, latest exam, and fee summary."""
    s     = _assert_owns_student(student_id)
    today = date.today()

    # Attendance stats — last 30 days
    since    = today - timedelta(days=30)
    att_rows = (StudentAttendance.query
                .filter_by(student_id=s.id)
                .filter(StudentAttendance.date >= since)
                .all())
    _on_leave_30 = sum(1 for r in att_rows if r.status == 'on_leave')
    _billable_30 = len(att_rows) - _on_leave_30
    att_stats = {
        'total':    len(att_rows),
        'present':  sum(1 for r in att_rows if r.status == 'present'),
        'absent':   sum(1 for r in att_rows if r.status == 'absent'),
        'late':     sum(1 for r in att_rows if r.status == 'late'),
        'on_leave': _on_leave_30,
        'excused':  sum(1 for r in att_rows if r.status == 'excused'),
        'att_pct':  round(
            (sum(1 for r in att_rows if r.status in ('present', 'late')) / _billable_30 * 100), 1
        ) if _billable_30 > 0 else 0.0,
    }

    # Latest exam result
    latest_exam = None
    lr = (ExamResult.query
          .execution_options(include_all_years=True)
          .filter_by(student_id=s.id)
          .order_by(ExamResult.id.desc())
          .first())
    if lr and lr.exam:
        e = lr.exam
        latest_exam = {
            'name':      e.display_name,
            'subject':   e.subject.name if e.subject else None,
            'marks':     float(lr.marks) if lr.marks is not None else None,
            'max_marks': float(e.max_marks),
            'grade':     lr.grade_letter,
            'is_pass':   lr.is_pass,
            'date':      e.exam_date.isoformat() if e.exam_date else None,
        }

    # Fee summary across all academic years. Cancelled fees are excluded — they
    # are no longer active fees, outstanding balances, or collectible amounts.
    fee_records  = (FeeRecord.query
                    .execution_options(include_all_years=True)
                    .filter_by(student_id=s.id)
                    .filter(FeeRecord.cancelled_at.is_(None))
                    .all())
    total_fees = sum(float(r.net_amount) for r in fee_records)
    total_paid = sum(float(r.total_paid)  for r in fee_records)

    profile = _student_brief(s)
    profile.update({
        'date_of_birth':      s.date_of_birth.isoformat() if s.date_of_birth else None,
        'nationality':        s.nationality,
        'address':            s.address,
        'phone':              s.phone,
        'enrollment_date':    s.enrollment_date.isoformat() if s.enrollment_date else None,
        'guardian_name':      s.guardian_name,
        'guardian_phone':     s.guardian_phone,
        'guardian_relation':  s.guardian_relation,
    })

    return ok(
        student=profile,
        attendance_last30=att_stats,
        latest_exam=latest_exam,
        fees_summary={
            'total':     total_fees,
            'paid':      total_paid,
            'remaining': total_fees - total_paid,
        },
    )


# ─── Attendance history ───────────────────────────────────────────────────────

@mobile_api_bp.route('/parent/children/<int:student_id>/attendance', methods=['GET'])
@jwt_required()
@role_required('parent')
def parent_child_attendance(student_id):
    """
    Attendance records for a specific date range.
    Query params: start (YYYY-MM-DD), end (YYYY-MM-DD) — default: last 30 days.
    Range is capped at 365 days.
    """
    s   = _assert_owns_student(student_id)
    end = date.today()
    start = end - timedelta(days=30)

    try:
        if request.args.get('start'):
            start = _dt.strptime(request.args['start'], '%Y-%m-%d').date()
        if request.args.get('end'):
            end = _dt.strptime(request.args['end'], '%Y-%m-%d').date()
    except ValueError:
        return err('invalid date format — use YYYY-MM-DD')

    if (end - start).days > 365:
        start = end - timedelta(days=365)

    rows = (StudentAttendance.query
            .execution_options(include_all_years=True)
            .filter_by(student_id=s.id)
            .filter(StudentAttendance.date.between(start, end))
            .order_by(StudentAttendance.date.desc())
            .all())

    _on_leave_rng = sum(1 for r in rows if r.status == 'on_leave')
    _billable_rng = len(rows) - _on_leave_rng
    summary = {
        'total':    len(rows),
        'present':  sum(1 for r in rows if r.status == 'present'),
        'absent':   sum(1 for r in rows if r.status == 'absent'),
        'late':     sum(1 for r in rows if r.status == 'late'),
        'on_leave': _on_leave_rng,
        'excused':  sum(1 for r in rows if r.status == 'excused'),
        'att_pct':  round(
            (sum(1 for r in rows if r.status in ('present', 'late')) / _billable_rng * 100), 1
        ) if _billable_rng > 0 else 0.0,
    }

    return ok(
        student_id=s.id,
        range={'start': start.isoformat(), 'end': end.isoformat()},
        summary=summary,
        records=[
            {
                'date':      r.date.isoformat(),
                'status':    r.status,
                'check_in':  _fmt_time(r.check_in),
                'check_out': _fmt_time(r.check_out),
                'source':    r.source,
                'notes':     r.notes,
            }
            for r in rows
        ],
    )


# ─── Fee records + installments ───────────────────────────────────────────────

@mobile_api_bp.route('/parent/children/<int:student_id>/fees', methods=['GET'])
@jwt_required()
@role_required('parent')
def parent_child_fees(student_id):
    """All fee records with installment detail across all academic years."""
    s = _assert_owns_student(student_id)

    records = (FeeRecord.query
               .execution_options(include_all_years=True)
               .options(joinedload(FeeRecord.fee_type),
                        joinedload(FeeRecord.academic_year))
               .filter_by(student_id=s.id)
               .filter(FeeRecord.cancelled_at.is_(None))
               .order_by(FeeRecord.id.desc())
               .all())

    # P1: one batched installment query for the student's records instead of a
    # separate query per record per access (FeeRecord.installments is
    # lazy='dynamic', so every `rec.installments` iteration AND every
    # `rec.total_paid` re-ran its own SELECT). The batch is scoped by the
    # already-ownership-verified fee_record ids; the ORM tenant scope applies
    # to it exactly as it did to the dynamic relationship queries (same school
    # + view-year criteria — intentionally NOT include_all_years, preserving
    # the previous per-record query semantics byte-for-byte).
    inst_by_record: dict[int, list] = {}
    rec_ids = [r.id for r in records]
    if rec_ids:
        for inst in (FeeInstallment.query
                     .filter(FeeInstallment.fee_record_id.in_(rec_ids))
                     .order_by(FeeInstallment.id)
                     .all()):
            inst_by_record.setdefault(inst.fee_record_id, []).append(inst)

    grand_total = grand_paid = 0.0
    records_out = []
    for rec in records:
        rec_installments = inst_by_record.get(rec.id, [])
        net  = float(rec.net_amount)
        paid = float(sum((i.received_amount or 0) for i in rec_installments))
        grand_total += net
        grand_paid  += paid

        installments = [
            {
                'id':              i.id,
                'no':              i.installment_no,
                'amount':          float(i.amount),
                'received_amount': float(i.received_amount or 0),
                'remaining':       float(i.amount) - float(i.received_amount or 0),
                'due_date':        i.due_date.isoformat() if i.due_date else None,
                'paid_date':       i.paid_date.isoformat() if i.paid_date else None,
                'status':          i.status,
                'receipt_no':      i.receipt_no,
            }
            for i in rec_installments
        ]

        records_out.append({
            'id':           rec.id,
            'fee_type':     rec.fee_type.name if rec.fee_type else None,
            'year':         rec.academic_year.name if rec.academic_year else None,
            'total':        float(rec.total_amount),
            'discount':     float(rec.discount or 0),
            'net':          net,
            'paid':         paid,
            'remaining':    net - paid,
            'installments': installments,
        })

    return ok(
        student_id=s.id,
        summary={
            'total':     grand_total,
            'paid':      grand_paid,
            'remaining': grand_total - grand_paid,
        },
        records=records_out,
    )


# ─── Grades / exam results ────────────────────────────────────────────────────

@mobile_api_bp.route('/parent/children/<int:student_id>/grades', methods=['GET'])
@jwt_required()
@role_required('parent')
def parent_child_grades(student_id):
    """All exam results across all academic years, newest first."""
    s = _assert_owns_student(student_id)

    # P1: eager-load the relationships the serializer touches (exam → subject /
    # section → grade / exam_type, and the result's academic_year) in the SAME
    # statement instead of ~5 lazy queries per row. Loader criteria semantics
    # are unchanged: the school filter still applies to every joined entity
    # (with_loader_criteria, include_aliases=True) and include_all_years on
    # this statement governs the joined loads exactly as it governed the lazy
    # loads it replaces.
    results = (ExamResult.query
               .execution_options(include_all_years=True)
               .options(
                   joinedload(ExamResult.exam).joinedload(Exam.subject),
                   joinedload(ExamResult.exam)
                       .joinedload(Exam.section)
                       .joinedload(Section.grade),
                   joinedload(ExamResult.exam).joinedload(Exam.exam_type),
                   joinedload(ExamResult.academic_year),
               )
               .filter_by(student_id=s.id)
               .order_by(ExamResult.id.desc())
               .all())

    return ok(
        student_id=s.id,
        count=len(results),
        results=[
            {
                'id':          r.id,
                'exam':        r.exam.display_name  if r.exam else None,
                'subject':     r.exam.subject.name  if r.exam and r.exam.subject  else None,
                'section':     r.exam.section.name  if r.exam and r.exam.section  else None,
                'grade_label': (r.exam.section.grade.name
                                if r.exam and r.exam.section and r.exam.section.grade
                                else None),
                'exam_date':   r.exam.exam_date.isoformat() if r.exam and r.exam.exam_date else None,
                'max_marks':   float(r.exam.max_marks)  if r.exam else None,
                'pass_marks':  float(r.exam.pass_marks) if r.exam else None,
                'marks':       float(r.marks) if r.marks is not None else None,
                'grade':       r.grade_letter,
                'is_pass':     r.is_pass,
                'rank':        r.rank,
                'notes':       r.notes,
                'year':        r.academic_year.name if r.academic_year else None,
            }
            for r in results
        ],
    )


# ─── Exams for child's section ────────────────────────────────────────────────

@mobile_api_bp.route('/parent/children/<int:student_id>/exams', methods=['GET'])
@jwt_required()
@role_required('parent')
def parent_child_exams(student_id):
    """
    Exams scheduled for the child's section.
    Default window: 30 days before today → 60 days ahead.
    Query params (optional, both required together): start, end (YYYY-MM-DD) —
    one explicit exam-history window, see _parent_exam_history().
    """
    s = _assert_owns_student(student_id)

    raw_start = (request.args.get('start') or '').strip()
    raw_end   = (request.args.get('end') or '').strip()

    # Institutes resolve exams by study group, never by section. Decided from
    # the authenticated school, not from the student's missing section.
    institute = _user_institute()
    if institute is not None:
        return _institute_parent_exams(s, institute, raw_start, raw_end)

    if raw_start or raw_end:
        return _parent_exam_history(s, raw_start, raw_end)

    if not s.section_id:
        return ok(student_id=s.id, exams=[])

    today = date.today()
    since = today - timedelta(days=30)
    until = today + timedelta(days=60)

    exams = (Exam.query
             .filter_by(section_id=s.section_id)
             .filter(Exam.exam_date.between(since, until))
             .order_by(Exam.exam_date.asc())
             .all())

    return ok(
        student_id=s.id,
        exams=[_parent_exam_item(e, today) for e in exams],
    )


# Exam history (new mobile client): the app walks back one window at a time.
_EXAM_HISTORY_MAX_SPAN_DAYS = 30    # inclusive calendar days per window
# The app never asks for anything older than today - 364; one extra day of
# grace absorbs device/server clock and timezone differences around midnight.
_EXAM_HISTORY_HORIZON_DAYS  = 365


def _parent_exam_item(e: Exam, today: date) -> dict:
    return {
        'id':          e.id,
        'name':        e.display_name,
        'subject':     e.subject.name if e.subject else None,
        'exam_date':   e.exam_date.isoformat() if e.exam_date else None,
        'max_marks':   float(e.max_marks),
        'pass_marks':  float(e.pass_marks),
        'notes':       e.notes,
        'is_upcoming': e.exam_date >= today if e.exam_date else None,
    }


def _parse_exam_history_window(raw_start: str, raw_end: str):
    """Validate one exam-history window: (start, end, None) or
    (None, None, error_response). Shared by the school and institute paths so
    both enforce the identical ≤30-day, one-year-horizon contract."""
    if not raw_start or not raw_end:
        return None, None, err('start and end must be supplied together')
    try:
        start = _dt.strptime(raw_start, '%Y-%m-%d').date()
        end   = _dt.strptime(raw_end, '%Y-%m-%d').date()
    except ValueError:
        return None, None, err('invalid date format — use YYYY-MM-DD')
    if start > end:
        return None, None, err('start must not be after end')
    if (end - start).days + 1 > _EXAM_HISTORY_MAX_SPAN_DAYS:
        return None, None, err(
            f'range must not exceed {_EXAM_HISTORY_MAX_SPAN_DAYS} days')

    today = date.today()
    if (start < today - timedelta(days=_EXAM_HISTORY_HORIZON_DAYS)
            or end > today + timedelta(days=1)):
        return None, None, err('range is outside the one-year history window')
    return start, end, None


def _result_proven_exams(s: Student, school_id: int, start: date, end: date):
    """Exams inside [start, end] this student has an ExamResult for, in any
    academic year. include_all_years is set on this one statement only; the
    school filter stays active and is also pinned explicitly. Exam.subject and
    Exam.exam_type are eager-loaded in the same statement: a lazy load would
    re-apply the active-year scope and drop a previous year's subject."""
    return (Exam.query
            .execution_options(include_all_years=True)
            .join(ExamResult, ExamResult.exam_id == Exam.id)
            .options(joinedload(Exam.subject), joinedload(Exam.exam_type))
            .filter(ExamResult.student_id == s.id,
                    ExamResult.school_id == school_id,
                    Exam.school_id == school_id,
                    Exam.exam_date.between(start, end))
            .all())


def _parent_exam_history(s: Student, raw_start: str, raw_end: str):
    """
    Exams inside one explicit window (≤30 days, within the last year) for an
    ownership-verified student. An exam is returned only when it is
    attributable to THIS student — a previous section is never inferred:

      1. current: exams of the student's CURRENT section. The ORM active-year
         scope stays on, exactly like the default view.
      2. proven:  exams this student has an ExamResult for, in any academic
         year (_result_proven_exams).
    """
    start, end, error = _parse_exam_history_window(raw_start, raw_end)
    if error is not None:
        return error
    today = date.today()

    by_id: dict[int, Exam] = {}

    if s.section_id:
        for e in (Exam.query
                  .options(joinedload(Exam.subject), joinedload(Exam.exam_type))
                  .filter_by(section_id=s.section_id)
                  .filter(Exam.exam_date.between(start, end))
                  .all()):
            by_id[e.id] = e

    for e in _result_proven_exams(s, g.mobile_user.school_id, start, end):
        by_id.setdefault(e.id, e)

    exams = sorted(by_id.values(), key=lambda e: (e.exam_date, e.id))
    return ok(
        student_id=s.id,
        exams=[_parent_exam_item(e, today) for e in exams],
    )


def _institute_parent_exams(s: Student, school: School, raw_start: str, raw_end: str):
    """
    INSTITUTE exams for an ownership-verified student. Same contract as the
    school path — default window (-30/+60 days) or one explicit ≤30-day
    history window with identical validation — resolved through study groups:

      default: exams of the groups the student is CURRENTLY enrolled in
               (active enrollment, active group, active academic year) — the
               institute counterpart of "the student's current section" —
               excluding a past exam held before the student joined.
      history: (1) exams of any group of this institute whose membership
               covered the exam date (enrolled_at / ended_at, local time), in
               any year, and (2) exams proven by the student's own ExamResult,
               exactly as in the school path — so a result survives an ended
               membership or a deactivated group.

    No client value selects a group: the group set is derived here. Every
    exam query pins Exam.school_id to the authenticated user's institute.
    Items carry the school fields plus additive group_id / group_name.
    """
    today = date.today()
    exam_opts = (joinedload(Exam.subject), joinedload(Exam.exam_type))

    if raw_start or raw_end:
        start, end, error = _parse_exam_history_window(raw_start, raw_end)
        if error is not None:
            return error

        memberships: dict[int, list] = {}
        for enr, grp in student_enrollment_history(school.id, s.id):
            memberships.setdefault(grp.id, []).append(enr)

        by_id: dict[int, Exam] = {}
        if memberships:
            for e in (Exam.query
                      .execution_options(**_OPTS)
                      .options(*exam_opts)
                      .filter(Exam.school_id == school.id,
                              Exam.institute_group_id.in_(list(memberships)),
                              Exam.exam_date.between(start, end))
                      .all()):
                if any(inst_att.enrollment_covers_date(enr, e.exam_date, school)
                       for enr in memberships[e.institute_group_id]):
                    by_id[e.id] = e
        for e in _result_proven_exams(s, school.id, start, end):
            by_id.setdefault(e.id, e)
        exams = sorted(by_id.values(), key=lambda e: (e.exam_date, e.id))
    else:
        year_id = _current_year_id(school.id)
        current = {grp.id: enr for enr, grp in
                   (student_current_enrollments(school.id, year_id, s.id)
                    if year_id else [])}
        exams = (Exam.query
                 .execution_options(**_OPTS)
                 .options(*exam_opts)
                 .filter(Exam.school_id == school.id,
                         Exam.academic_year_id == year_id,
                         Exam.institute_group_id.in_(list(current)),
                         Exam.exam_date.between(today - timedelta(days=30),
                                                today + timedelta(days=60)))
                 .order_by(Exam.exam_date.asc(), Exam.id.asc())
                 .all()) if current else []
        # The same membership-date rule as the history window, so one exam is
        # never visible in one mode and hidden in the other: a past exam held
        # before the student joined the group is not theirs. Always true for
        # an upcoming exam of a current group.
        exams = [e for e in exams if inst_att.enrollment_covers_date(
            current[e.institute_group_id], e.exam_date, school)]

    names = _group_names(school.id, (e.institute_group_id for e in exams))
    return ok(
        student_id=s.id,
        exams=[{**_parent_exam_item(e, today),
                'group_id':   e.institute_group_id,
                'group_name': names.get(e.institute_group_id)}
               for e in exams],
    )


# ─── Class schedule ───────────────────────────────────────────────────────────

_DAY_NAMES = {
    0: 'الأحد', 1: 'الاثنين', 2: 'الثلاثاء',
    3: 'الأربعاء', 4: 'الخميس', 5: 'الجمعة', 6: 'السبت',
}


@mobile_api_bp.route('/parent/children/<int:student_id>/schedule', methods=['GET'])
@jwt_required()
@role_required('parent')
def parent_child_schedule(student_id):
    """Weekly class schedule for the child's current section."""
    s = _assert_owns_student(student_id)

    if not s.section_id:
        return ok(student_id=s.id, schedule=[])

    schedules = (Schedule.query
                 .filter_by(section_id=s.section_id)
                 .order_by(Schedule.day_of_week, Schedule.start_time)
                 .all())
    # Grade fallback: when the school manages timetables by grade (no per-section
    # schedule), return the grade-level schedule for the student's grade.
    if not schedules and s.section and s.section.grade_id:
        schedules = (Schedule.query
                     .filter_by(grade_id=s.section.grade_id, section_id=None)
                     .order_by(Schedule.day_of_week, Schedule.start_time)
                     .all())

    # P2: ok_etag adds HTTP validation — clients that send If-None-Match get a
    # bodyless 304 when the weekly schedule is unchanged; all others receive
    # the exact same 200 payload as before.
    return ok_etag(
        student_id=s.id,
        section=s.section.name if s.section else None,
        grade=s.section.grade.name if s.section and s.section.grade else None,
        schedule=[
            {
                'id':           sch.id,
                'day':          sch.day_of_week,
                'day_name':     _DAY_NAMES.get(sch.day_of_week, ''),
                'subject':      sch.subject.name if sch.subject else None,
                'subject_code': sch.subject.code if sch.subject else None,
                'teacher':      sch.teacher.full_name if sch.teacher else None,
                'start_time':   _fmt_time(sch.start_time),
                'end_time':     _fmt_time(sch.end_time),
                'room':         sch.room,
            }
            for sch in schedules
        ],
    )


# ─── Notifications ────────────────────────────────────────────────────────────

@mobile_api_bp.route('/parent/notifications', methods=['GET'])
@jwt_required()
@role_required('parent')
def parent_notifications():
    """
    Paginated notifications visible to this parent.
    Query params: limit (default 50, max 100), offset (default 0).
    """
    user   = g.mobile_user
    limit, offset = page_args(default_limit=50, max_limit=100)

    # Explicit school_id guard: notification_visible_to() filters by user/role
    # but has no school filter. Without this, role-broadcast notifications from
    # other schools could appear in the feed (the ORM scope is now set correctly
    # for mobile, but the explicit guard is defence-in-depth).
    q     = (Notification.query
             .filter(
                 Notification.school_id == user.school_id,
                 notification_visible_to(user),
             )
             .order_by(Notification.created_at.desc()))
    total = q.count()
    rows  = q.offset(offset).limit(limit).all()

    # P1: read receipts for THIS PAGE only (was: every receipt the user ever
    # created — unbounded growth). Scope: this user's receipts, this page's
    # notification ids.
    page_ids = [n.id for n in rows]
    read_ids = {
        r[0]
        for r in NotificationRead.query
        .with_entities(NotificationRead.notification_id)
        .filter(NotificationRead.user_id == user.id,
                NotificationRead.notification_id.in_(page_ids))
        .all()
    } if page_ids else set()

    return ok(
        total=total,
        limit=limit,
        offset=offset,
        notifications=[
            {
                'id':      n.id,
                'title':   n.title,
                'body':    n.body,
                'ntype':   n.ntype,
                'is_read': n.id in read_ids,
                'sent_at': n.created_at.replace(tzinfo=timezone.utc).isoformat() if n.created_at else None,
            }
            for n in rows
        ],
    )


# ─── Homework for child ───────────────────────────────────────────────────────

@mobile_api_bp.route('/parent/children/<int:student_id>/homework', methods=['GET'])
@jwt_required()
@role_required('parent')
def parent_child_homework(student_id):
    """
    Homework assigned to the child's current section.
    Returns active, published homework for the active academic year only.

    Blocked if the school's homework module is disabled (api_access action).
    """
    from app.utils.school_config import get_school_config
    user = g.mobile_user
    cfg  = get_school_config(user.school_id)
    if not cfg.action_enabled('homework', 'api_access'):
        return err('الوصول إلى الواجبات غير مفعل لهذه المدرسة.', 403)

    s = _assert_owns_student(student_id)

    # Optional pagination (limit/offset — the API's convention). A request with
    # neither parameter keeps the original unpaginated response exactly; only a
    # paginated request gets the total/limit/offset metadata.
    page_meta = {}
    if 'limit' in request.args or 'offset' in request.args:
        limit, offset = page_args(default_limit=20, max_limit=50)
        page_meta = {'limit': limit, 'offset': offset}

    # Institutes resolve homework by study group, never by section. Decided
    # from the authenticated school, not from the student's missing section.
    institute = _user_institute()
    if institute is not None:
        return _institute_parent_homework(s, institute, page_meta)

    if not s.section_id:
        if page_meta:
            page_meta['total'] = 0
        return ok(student_id=s.id, count=0, **page_meta, homework=[])

    # Resolve the school's active academic year. bypass_tenant_scope=True + explicit
    # school_id guard so this lookup is deterministic regardless of ORM scope state.
    year = (AcademicYear.query
            .execution_options(bypass_tenant_scope=True)
            .filter_by(school_id=user.school_id, is_current=True)
            .first())

    q = (Homework.query
         .execution_options(bypass_tenant_scope=True)
         .filter_by(section_id=s.section_id, is_active=True, school_id=user.school_id))
    if year:
        q = q.filter_by(academic_year_id=year.id)
    # Only show homework that has been published: publish_date <= the SCHOOL's
    # local today (not the UTC server date).
    q = q.filter(published_clause(school_local_today(user.school_id)))
    q = q.order_by(Homework.publish_date.desc(), Homework.id.desc())
    if page_meta:
        page_meta['total'] = q.count()
        rows = q.offset(page_meta['offset']).limit(page_meta['limit']).all()
    else:
        rows = q.all()

    # Image #2/#3 of every image homework in this response: ONE query (none
    # when no row is an image homework).
    from app.utils.homework_attachments import (image_paths, images_payload,
                                                load_extra_images)
    extras = load_extra_images(
        [hw.id for hw in rows if hw.attachment_type == 'image'], user.school_id)

    def school_item(hw):
        # The unchanged legacy item plus the additive images list (image #1 =
        # the same attachment_url; [] for a PDF or no attachment).
        item = _parent_homework_item(hw)
        item['images'] = images_payload(image_paths(hw, extras.get(hw.id)), photo_url,
                                        primary_url=item['attachment_url'])
        return item

    return ok(
        student_id=s.id,
        section=s.section.name if s.section else None,
        count=len(rows),
        **page_meta,
        homework=[school_item(hw) for hw in rows],
    )


def _hw_url(hw):
    if not hw.attachment_path:
        return None
    # Always resolve through photo_url so that when PRIVATE_UPLOADS_ENABLED is
    # on a stored full Supabase URL (private bucket) is re-signed to a
    # /media-proxy URL the app can open. Returning it raw would 400 against
    # the private bucket. photo_url returns http(s) values unchanged when the
    # feature is off, so behaviour is unchanged in that mode.
    return photo_url(hw.attachment_path)


def _hw_file_name(path):
    if not path:
        return None
    import os
    from urllib.parse import urlparse
    if path.startswith(('http://', 'https://')):
        return os.path.basename(urlparse(path).path) or None
    return os.path.basename(path) or None


def _parent_homework_item(hw) -> dict:
    """One parent homework item — the exact school contract. The institute
    path adds group_id / group_name on top of this."""
    return {
        'id':              hw.id,
        'homework_id':     hw.id,
        'title':           hw.title,
        'subject':         hw.subject.name if hw.subject else None,
        'subject_name':    hw.subject.name if hw.subject else None,
        'teacher_name':    hw.teacher.full_name if hw.teacher else None,
        'grade_name':      (hw.section.grade.name
                            if hw.section and hw.section.grade else None),
        'section_name':    hw.section.name if hw.section else None,
        'assigned_at':     hw.publish_date.isoformat() if hw.publish_date else None,
        'publish_date':    hw.publish_date.isoformat() if hw.publish_date else None,
        'due_date':        hw.due_date.isoformat() if hw.due_date else None,
        'description':     hw.description,
        'status':          'active' if hw.is_active else 'inactive',
        'attachment_url':  _hw_url(hw),
        'attachment_type': hw.attachment_type,
        'file_name':       _hw_file_name(hw.attachment_path),
        'file_size':       None,
        'is_pdf':          hw.attachment_type == 'pdf',
        'submitted_status': 'not_submitted',
    }


def _institute_parent_homework(s: Student, school: School, page_meta: dict):
    """
    INSTITUTE homework for an ownership-verified student: active, published
    (publish_date <= today) homework of the ACTIVE academic year whose
    institute_group_id is one of the student's CURRENT groups (active
    enrollment in an active group) — the same audience the web notification
    targets. Same ordering and the same optional limit/offset contract as the
    school path; items carry the school fields plus group_id / group_name.

    Fails closed: no active year or no current group -> an empty list, never
    a wider audience. Nothing is read from the client except pagination.
    """
    year_id = _current_year_id(school.id)
    group_ids = ([grp.id for _, grp in
                  student_current_enrollments(school.id, year_id, s.id)]
                 if year_id else [])
    if not group_ids:
        if page_meta:
            page_meta['total'] = 0
        return ok(student_id=s.id, section=None, count=0, **page_meta, homework=[])

    q = (Homework.query
         .execution_options(**_OPTS)
         .options(joinedload(Homework.subject), joinedload(Homework.teacher))
         .filter(Homework.school_id == school.id,
                 Homework.academic_year_id == year_id,
                 Homework.is_active.is_(True),
                 Homework.institute_group_id.in_(group_ids),
                 published_clause(school_local_today(school)))
         .order_by(Homework.publish_date.desc(), Homework.id.desc()))
    if page_meta:
        page_meta['total'] = q.count()
        rows = q.offset(page_meta['offset']).limit(page_meta['limit']).all()
    else:
        rows = q.all()

    names = _group_names(school.id, (hw.institute_group_id for hw in rows))
    return ok(
        student_id=s.id,
        section=None,
        count=len(rows),
        **page_meta,
        homework=[{**_parent_homework_item(hw),
                   'group_id':   hw.institute_group_id,
                   'group_name': names.get(hw.institute_group_id)}
                  for hw in rows],
    )


# ─── Institute study groups + weekly timetable ────────────────────────────────

# Additive evaluation payload of the institute groups endpoint. The attendance
# window is counted in the SCHOOL's local days (inst_att.local_today) — the
# same clock the sessions were materialized with — so the two cannot drift.
_INSTITUTE_EVAL_WINDOW_DAYS = 30
# No result cap: nothing in the data model bounds how many exams a group may
# hold, so any fixed LIMIT could silently truncate the evaluation. The query is
# already bounded by the child's own current-year groups and stays ONE SELECT.


@mobile_api_bp.route('/parent/children/<int:student_id>/institute/groups', methods=['GET'])
@jwt_required()
@role_required('parent')
def parent_child_institute_groups(student_id):
    """
    The child's CURRENT study groups with their weekly slots — also the
    institute student's weekly timetable. Read-only.

    Scope (server-side only): an ACTIVE enrollment of THIS student in an
    ACTIVE group of the authenticated user's institute and its ACTIVE academic
    year. Ended memberships, deactivated groups, other years and other
    institutes never appear. Slots are the group's active weekly rules.

    Also returns, for the SAME scope, the child's existing per-lesson
    attendance of the last 30 institute-local days (attendance_records) and the
    stored score / max_score of the child's institute exams across ALL of those
    groups (evaluation_results). Both are read-only projections of existing
    rows: nothing is created, and no absence is inferred.

    Queries: school, year, enrollments+groups (one join), subjects, instructor
    names, slots, attendance, results — a fixed count regardless of how many
    groups.
    """
    s = _assert_owns_student(student_id)
    school = _user_institute()
    if school is None:
        return err('institute_not_available', 404)

    year_id = _current_year_id(school.id)
    pairs = student_current_enrollments(school.id, year_id, s.id) if year_id else []
    group_ids = [grp.id for _, grp in pairs]

    subjects = _subject_names(school.id, (grp.subject_id for _, grp in pairs))
    instructor_ids = {grp.instructor_id for _, grp in pairs if grp.instructor_id}
    instructors = dict(db.session.query(Employee.id, Employee.full_name)
                       .filter(Employee.school_id == school.id,
                               Employee.id.in_(instructor_ids))
                       .execution_options(**_OPTS)
                       .all()) if instructor_ids else {}
    slots = (inst_att.slots_by_group(school.id, year_id, group_ids, active_only=True)
             if group_ids else {})

    # ── Attendance of the LAST 30 SCHOOL-LOCAL DAYS ─────────────────────────
    # Existing rows only, written by the instructor/admin session-attendance
    # flow — nothing is materialized or created here. ONE bounded query: the
    # records of THIS child joined to the sessions of the child's OWN current
    # groups (group_ids, already resolved above by student_current_enrollments:
    # ACTIVE enrollment + ACTIVE group + this institute + current year). The
    # join carries school_id on both sides, so a record can never be paired
    # with another school's session. An unmarked lesson simply has no row —
    # omission is NOT an absence, and none is invented.
    today = inst_att.local_today(school)
    window_start = today - timedelta(days=_INSTITUTE_EVAL_WINDOW_DAYS - 1)
    attendance_rows = (
        db.session.query(InstituteAttendanceRecord.status,
                         InstituteAttendanceSession.session_date)
        .join(InstituteAttendanceSession,
              and_(InstituteAttendanceSession.id
                   == InstituteAttendanceRecord.session_id,
                   InstituteAttendanceSession.school_id
                   == InstituteAttendanceRecord.school_id))
        .filter(InstituteAttendanceRecord.school_id == school.id,
                InstituteAttendanceRecord.student_id == s.id,
                InstituteAttendanceSession.school_id == school.id,
                InstituteAttendanceSession.academic_year_id == year_id,
                InstituteAttendanceSession.group_id.in_(group_ids),
                InstituteAttendanceSession.session_date >= window_start,
                InstituteAttendanceSession.session_date <= today)
        .execution_options(**_OPTS)
        .order_by(InstituteAttendanceSession.session_date.desc(),
                  InstituteAttendanceSession.start_time.desc(),
                  InstituteAttendanceRecord.id.desc())
        .all()) if group_ids and year_id else []

    # ── Authoritative score / max_score for the client-side evaluation ──────
    # THIS child's stored institute exam results across the child's OWN current
    # groups. A school-section exam can never appear: institute_group_id must
    # be one of group_ids. uq_exam_student guarantees one result row per
    # (exam, student), so the join cannot duplicate a result.
    #
    # Column projection, not entities: six scalars, no identity map, no lazy
    # relationship and no unused column (grade_letter, rank, notes, the exam's
    # name/type/subject/section …). The unusable rows are discarded by the
    # DATABASE — marks IS NOT NULL and max_marks > 0, where a NULL max_marks
    # fails the comparison — so they are never transferred or decoded.
    evaluation_rows = (db.session.query(ExamResult.id,
                                        Exam.id,
                                        Exam.institute_group_id,
                                        Exam.exam_date,
                                        ExamResult.marks,
                                        Exam.max_marks)
                       .join(Exam, Exam.id == ExamResult.exam_id)
                       .filter(ExamResult.student_id == s.id,
                               ExamResult.school_id == school.id,
                               ExamResult.academic_year_id == year_id,
                               Exam.school_id == school.id,
                               Exam.institute_group_id.in_(group_ids),
                               ExamResult.marks.isnot(None),
                               Exam.max_marks > 0)
                       .execution_options(**_OPTS)
                       .order_by(Exam.exam_date.desc(), ExamResult.id.desc())
                       .all()) if group_ids and year_id else []

    return ok(
        student_id=s.id,
        count=len(pairs),
        groups=[
            {
                'group_id':        grp.id,
                'name':            grp.name,
                'subject': {
                    'id':   grp.subject_id,
                    'name': subjects.get(grp.subject_id),
                },
                'instructor_name': instructors.get(grp.instructor_id),
                'start_date':      grp.start_date.isoformat() if grp.start_date else None,
                'end_date':        grp.end_date.isoformat() if grp.end_date else None,
                'enrolled_at':     inst_att.to_local_iso(enr.enrolled_at, school),
                'slots': [
                    {
                        'day_of_week': slot.day_of_week,
                        'day_label':   inst_att.day_name(slot.day_of_week),
                        'start_time':  _fmt_time(slot.start_time),
                        'end_time':    _fmt_time(slot.end_time),
                    }
                    for slot in slots.get(grp.id, [])
                ],
            }
            for enr, grp in pairs
        ],
        # Canonical stored statuses, unmapped: present / late / absent /
        # excused. Only rows a human actually recorded appear here.
        attendance_records=[
            {
                'date':   session_date.isoformat() if session_date else None,
                'status': status,
            }
            for status, session_date in attendance_rows
        ],
        # Unusable rows (NULL score, NULL or non-positive max_score) were
        # already OMITTED by the query above — never coerced to zero — so the
        # client can never divide by a missing or non-positive maximum.
        evaluation_results=[
            {
                'result_id': result_id,
                'exam_id':   exam_id,
                'group_id':  group_id,
                'exam_date': exam_date.isoformat() if exam_date else None,
                'score':     float(marks),
                'max_score': float(max_marks),
            }
            for (result_id, exam_id, group_id,
                 exam_date, marks, max_marks) in evaluation_rows
        ],
    )


# ─── Institute per-lesson attendance ──────────────────────────────────────────

_INSTITUTE_ATT_MAX_SPAN_DAYS = 31     # inclusive calendar days per window
_INSTITUTE_ATT_DEFAULT_DAYS  = 30


@mobile_api_bp.route('/parent/children/<int:student_id>/institute/attendance',
                     methods=['GET'])
@jwt_required()
@role_required('parent')
def parent_child_institute_attendance(student_id):
    """
    The child's per-LESSON institute attendance in one date window. Read-only:
    listing never materializes a session or creates a record.

    Query params: start, end (YYYY-MM-DD) — both or neither. Neither: the most
    recent 30 days ending today (institute local date). Window ≤31 days.

    One row per lesson (group + date + start time), so two groups on one day
    stay two rows. status is present / absent / late / excused, or null when
    no status exists for this student — NOT RECORDED, never an absence.
    See inst_att.student_lesson_attendance() for which lessons are included.
    """
    s = _assert_owns_student(student_id)
    school = _user_institute()
    if school is None:
        return err('institute_not_available', 404)

    raw_start = (request.args.get('start') or '').strip()
    raw_end   = (request.args.get('end') or '').strip()
    if raw_start or raw_end:
        if not raw_start or not raw_end:
            return err('start and end must be supplied together')
        try:
            start = _dt.strptime(raw_start, '%Y-%m-%d').date()
            end   = _dt.strptime(raw_end, '%Y-%m-%d').date()
        except ValueError:
            return err('invalid date format — use YYYY-MM-DD')
        if start > end:
            return err('start must not be after end')
        if (end - start).days + 1 > _INSTITUTE_ATT_MAX_SPAN_DAYS:
            return err(f'range must not exceed {_INSTITUTE_ATT_MAX_SPAN_DAYS} days')
    else:
        end = inst_att.local_today(school)
        start = end - timedelta(days=_INSTITUTE_ATT_DEFAULT_DAYS - 1)

    lessons = inst_att.student_lesson_attendance(
        school, s.id, _current_year_id(school.id), start, end)

    subjects = _subject_names(school.id, (l['group'].subject_id for l in lessons))
    summary = {st: 0 for st in InstituteAttendanceRecord.STATUSES}
    summary['unrecorded'] = 0
    records = []
    for lesson in lessons:
        rec, sess, grp = lesson['record'], lesson.get('session'), lesson['group']
        status = rec.status if rec is not None else None
        summary[status or 'unrecorded'] = summary.get(status or 'unrecorded', 0) + 1
        records.append({
            'session_id':      sess.id if sess is not None else None,
            'group_id':        grp.id,
            'group_name':      grp.name,
            'subject_name':    subjects.get(grp.subject_id),
            'date':            lesson['date'].isoformat(),
            'start_time':      _fmt_time(lesson['start_time']),
            'end_time':        _fmt_time(lesson['end_time']),
            'status':          status,
            'lesson_recorded': bool(sess is not None and sess.is_recorded),
            'recorded_at':     (inst_att.to_local_iso(rec.recorded_at, school)
                                if rec is not None else None),
        })

    return ok(
        student_id=s.id,
        range={'start': start.isoformat(), 'end': end.isoformat()},
        summary=summary,
        count=len(records),
        records=records,
    )


# ─── Leave Requests & Complaints — labels ─────────────────────────────────────

_LEAVE_TYPES = {
    'sick':      'إجازة مرضية',
    'medical':   'موعد طبي',
    'family':    'ظرف عائلي',
    'travel':    'سفر',
    'emergency': 'طارئ',
    'other':     'أخرى',
}
_LEAVE_STATUS = {
    'pending':  'قيد الانتظار',
    'approved': 'موافق عليه',
    'rejected': 'مرفوض',
}
_COMPLAINT_TYPES = {
    'academic':       'أكاديمية',
    'administrative': 'إدارية',
    'financial':      'مالية',
    'transportation': 'النقل',
    'behavior':       'سلوكية',
    'other':          'أخرى',
}
_COMPLAINT_STATUS = {
    'new':          'جديدة',
    'under_review': 'قيد المراجعة',
    'replied':      'تم الرد',
    'closed':       'مغلقة',
}

# ─── Student leave-request attachment config ──────────────────────────────────

_ALLOWED_LEAVE_EXTS   = {'pdf', 'jpg', 'jpeg', 'png'}
_MAX_ATTACHMENT_BYTES = 15 * 1024 * 1024  # 15 MB
_LEAVE_BUCKET         = 'uploads'
_EXT_TO_MIME = {
    'pdf':  'application/pdf',
    'jpg':  'image/jpeg',
    'jpeg': 'image/jpeg',
    'png':  'image/png',
}


def _sniff_leave_content(file_bytes: bytes, ext: str) -> bool:
    """Return True when file_bytes actually match the declared extension.

    Checks the PDF magic header for PDFs; uses Pillow to verify image
    format for JPEG/PNG. Rejects renamed or spoofed files (e.g. .exe → .png).
    """
    if ext == 'pdf':
        return file_bytes[:5] == b'%PDF-'
    if ext in {'jpg', 'jpeg', 'png'}:
        try:
            import io
            from PIL import Image
            with Image.open(io.BytesIO(file_bytes)) as img:
                fmt = (img.format or '').lower()
            allowed = {'jpeg'} if ext in {'jpg', 'jpeg'} else {'png'}
            return fmt in allowed
        except Exception:
            return False
    return False


def _validate_leave_attachment(file):
    """Validate an uploaded attachment FileStorage.

    Returns (ext, size_bytes, None) on success or (None, None, error_code)
    on failure. Rewinds the file stream to position 0 before returning so
    the caller can pass the FileStorage directly to save_uploaded_file().
    """
    filename = file.filename or ''
    if '.' not in filename:
        return None, None, 'invalid_attachment_type'
    ext = filename.rsplit('.', 1)[1].lower()
    if ext not in _ALLOWED_LEAVE_EXTS:
        return None, None, 'invalid_attachment_type'

    file_bytes = file.read()
    if not file_bytes:
        return None, None, 'invalid_attachment_type'
    if len(file_bytes) > _MAX_ATTACHMENT_BYTES:
        return None, None, 'attachment_too_large'
    if not _sniff_leave_content(file_bytes, ext):
        return None, None, 'invalid_attachment_type'

    file.seek(0)
    return ext, len(file_bytes), None


def _leave_dict(r) -> dict:
    return {
        'id':               r.id,
        'student_id':       r.student_id,
        'student_name':     r.student.full_name if r.student else None,
        'leave_type':       r.leave_type,
        'leave_type_label': _LEAVE_TYPES.get(r.leave_type, r.leave_type),
        'start_date':       r.from_date.isoformat() if r.from_date else None,
        'end_date':         r.to_date.isoformat() if r.to_date else None,
        'reason':           r.notes,
        'status':           r.status,
        'status_label':     _LEAVE_STATUS.get(r.status, r.status),
        'admin_note':       r.manager_note,
        'source':           r.source or 'parent',
        'created_at':       (r.created_at.replace(tzinfo=timezone.utc).isoformat()
                             if r.created_at else None),
        'attachment': {
            'url':       photo_url(r.attachment_path),
            'file_name': r.attachment_name,
            'mime_type': r.attachment_mime,
            'size':      r.attachment_size,
        } if r.attachment_path else None,
    }


def _complaint_dict(c) -> dict:
    return {
        'id':             c.id,
        'student_id':     c.student_id,
        'student_name':   c.student.full_name if c.student else None,
        'category':       c.complaint_type,
        'category_label': _COMPLAINT_TYPES.get(c.complaint_type, c.complaint_type),
        'title':          c.title,
        'body':           c.details,
        'status':         c.status,
        'status_label':   _COMPLAINT_STATUS.get(c.status, c.status),
        'admin_reply':    c.manager_reply,
        'created_at':     (c.created_at.replace(tzinfo=timezone.utc).isoformat()
                           if c.created_at else None),
        'updated_at':     (c.updated_at.replace(tzinfo=timezone.utc).isoformat()
                           if c.updated_at else None),
    }


def _notify_managers_mobile(user, school_id: int, title: str, body: str) -> None:
    db.session.add(Notification(
        school_id=school_id,
        title=title,
        body=body,
        ntype='parent_request',
        target_role='school_admin',
        created_by=user.id,
    ))


# ─── Leave Request routes ─────────────────────────────────────────────────────

@mobile_api_bp.route('/parent/children/<int:student_id>/leave-requests', methods=['GET'])
@jwt_required()
@role_required('parent')
def parent_child_leave_requests(student_id):
    s    = _assert_owns_student(student_id)
    user = g.mobile_user
    rows = (LeaveRequest.query
            .execution_options(bypass_tenant_scope=True, include_all_years=True)
            .filter_by(student_id=s.id, school_id=user.school_id)
            .order_by(LeaveRequest.created_at.desc())
            .all())
    return ok(count=len(rows), requests=[_leave_dict(r) for r in rows])


@mobile_api_bp.route('/parent/children/<int:student_id>/leave-requests', methods=['POST'])
@jwt_required()
@role_required('parent')
def parent_child_create_leave_request(student_id):
    s    = _assert_owns_student(student_id)
    user = g.mobile_user

    # Support multipart/form-data (new clients, optional attachment) and
    # application/json (existing clients, no attachment) for backward compat.
    ct = request.content_type or ''
    if 'multipart/form-data' in ct:
        form       = request.form
        leave_type = (form.get('leave_type') or '').strip()
        start_str  = (form.get('start_date') or '').strip()
        end_str    = (form.get('end_date')   or '').strip()
        reason     = (form.get('reason')     or '').strip() or None
    else:
        data       = request.get_json(silent=True) or {}
        leave_type = (data.get('leave_type') or '').strip()
        start_str  = (data.get('start_date') or '').strip()
        end_str    = (data.get('end_date')   or '').strip()
        reason     = (data.get('reason')     or '').strip() or None

    if not leave_type:
        return err('required_field_missing: leave_type')
    if leave_type not in _LEAVE_TYPES:
        return err('invalid_leave_type')
    if not start_str:
        return err('required_field_missing: start_date')
    if not end_str:
        return err('required_field_missing: end_date')

    try:
        from_date = _dt.strptime(start_str, '%Y-%m-%d').date()
    except ValueError:
        return err('invalid_date_format: start_date')
    try:
        to_date = _dt.strptime(end_str, '%Y-%m-%d').date()
    except ValueError:
        return err('invalid_date_format: end_date')

    if to_date < from_date:
        return err('end_date_before_start_date')

    if not s.academic_year_id:
        return err('no_active_academic_year_for_student')

    # Optional attachment — only possible in multipart requests.
    attachment_path = None
    attachment_name = None
    attachment_mime = None
    attachment_size = None
    if 'multipart/form-data' in ct:
        file = request.files.get('attachment')
        if file and file.filename:
            ext, size, verr = _validate_leave_attachment(file)
            if verr:
                return err(verr)
            subfolder = f'schools/{s.school_id}/student-leave-requests/{s.id}'
            attachment_path = save_uploaded_file(
                file, subfolder,
                bucket=_LEAVE_BUCKET,
                allowed_exts=_ALLOWED_LEAVE_EXTS,
                max_size=_MAX_ATTACHMENT_BYTES,
            )
            if not attachment_path:
                return err('attachment_upload_failed')
            # Strip any client-supplied path components; store filename for display only.
            attachment_name = (file.filename or '').replace('\\', '/').rsplit('/', 1)[-1][:255]
            attachment_mime = _EXT_TO_MIME.get(ext, 'application/octet-stream')
            attachment_size = size

    leave = LeaveRequest(
        parent_id=user.id,
        student_id=s.id,
        school_id=s.school_id,
        academic_year_id=s.academic_year_id,
        leave_type=leave_type,
        from_date=from_date,
        to_date=to_date,
        notes=reason,
        attachment_path=attachment_path,
        attachment_name=attachment_name,
        attachment_mime=attachment_mime,
        attachment_size=attachment_size,
        status='pending',
    )
    db.session.add(leave)
    _notify_managers_mobile(user, s.school_id,
                            'طلب إجازة جديد',
                            f'تم تقديم طلب إجازة للطالب {s.full_name}.')
    try:
        db.session.commit()
    except Exception:
        db.session.rollback()
        # Orphan prevention: remove the uploaded object if the DB write failed.
        if attachment_path:
            delete_uploaded_file(attachment_path, bucket=_LEAVE_BUCKET)
        return err('server_error', 500)
    return ok(message='leave_request_created', request=_leave_dict(leave)), 201


@mobile_api_bp.route('/parent/children/<int:student_id>/leave-requests/<int:request_id>',
                     methods=['GET'])
@jwt_required()
@role_required('parent')
def parent_child_leave_request_detail(student_id, request_id):
    s    = _assert_owns_student(student_id)
    user = g.mobile_user
    leave = (LeaveRequest.query
             .execution_options(bypass_tenant_scope=True, include_all_years=True)
             .filter_by(id=request_id, student_id=s.id, school_id=user.school_id)
             .first())
    if not leave:
        return err('leave_request_not_found', 404)
    return ok(request=_leave_dict(leave))


@mobile_api_bp.route('/parent/children/<int:student_id>/leave-requests/<int:request_id>',
                     methods=['DELETE'])
@jwt_required()
@role_required('parent')
def parent_child_delete_leave_request(student_id, request_id):
    s    = _assert_owns_student(student_id)
    user = g.mobile_user
    leave = (LeaveRequest.query
             .execution_options(bypass_tenant_scope=True, include_all_years=True)
             .filter_by(id=request_id, parent_id=user.id,
                        student_id=s.id, school_id=user.school_id)
             .first())
    if not leave:
        return err('leave_request_not_found', 404)
    if leave.status != 'pending':
        return err('cannot_cancel_non_pending_request')
    attachment_path = leave.attachment_path
    db.session.delete(leave)
    db.session.commit()
    # Best-effort storage cleanup after the DB row is confirmed gone.
    if attachment_path:
        delete_uploaded_file(attachment_path, bucket=_LEAVE_BUCKET)
    return ok(message='leave_request_deleted')


# ─── Complaint routes ─────────────────────────────────────────────────────────

@mobile_api_bp.route('/parent/children/<int:student_id>/complaints', methods=['GET'])
@jwt_required()
@role_required('parent')
def parent_child_complaints(student_id):
    s    = _assert_owns_student(student_id)
    user = g.mobile_user
    rows = (Complaint.query
            .execution_options(bypass_tenant_scope=True, include_all_years=True)
            .filter_by(parent_id=user.id, student_id=s.id, school_id=user.school_id)
            .order_by(Complaint.created_at.desc())
            .all())
    return ok(count=len(rows), complaints=[_complaint_dict(c) for c in rows])


@mobile_api_bp.route('/parent/children/<int:student_id>/complaints', methods=['POST'])
@jwt_required()
@role_required('parent')
def parent_child_create_complaint(student_id):
    s    = _assert_owns_student(student_id)
    user = g.mobile_user
    data = request.get_json(silent=True) or {}

    category = (data.get('category') or '').strip()
    title    = (data.get('title')    or '').strip()
    body     = (data.get('body')     or '').strip()

    if not category:
        return err('required_field_missing: category')
    if category not in _COMPLAINT_TYPES:
        return err('invalid_category')
    if not title:
        return err('required_field_missing: title')
    if not body:
        return err('required_field_missing: body')

    if not s.academic_year_id:
        return err('no_active_academic_year_for_student')

    complaint = Complaint(
        parent_id=user.id,
        student_id=s.id,
        school_id=s.school_id,
        academic_year_id=s.academic_year_id,
        title=title,
        complaint_type=category,
        details=body,
        status='new',
    )
    db.session.add(complaint)
    _notify_managers_mobile(user, s.school_id,
                            'شكوى جديدة',
                            f'تم تقديم شكوى جديدة خاصة بالطالب {s.full_name}.')
    db.session.commit()
    return ok(message='complaint_created', complaint=_complaint_dict(complaint)), 201


@mobile_api_bp.route('/parent/children/<int:student_id>/complaints/<int:complaint_id>',
                     methods=['GET'])
@jwt_required()
@role_required('parent')
def parent_child_complaint_detail(student_id, complaint_id):
    s    = _assert_owns_student(student_id)
    user = g.mobile_user
    complaint = (Complaint.query
                 .execution_options(bypass_tenant_scope=True, include_all_years=True)
                 .filter_by(id=complaint_id, parent_id=user.id,
                             student_id=s.id, school_id=user.school_id)
                 .first())
    if not complaint:
        return err('complaint_not_found', 404)
    return ok(complaint=_complaint_dict(complaint))


@mobile_api_bp.route('/parent/children/<int:student_id>/complaints/<int:complaint_id>',
                     methods=['DELETE'])
@jwt_required()
@role_required('parent')
def parent_child_delete_complaint(student_id, complaint_id):
    s    = _assert_owns_student(student_id)
    user = g.mobile_user
    complaint = (Complaint.query
                 .execution_options(bypass_tenant_scope=True, include_all_years=True)
                 .filter_by(id=complaint_id, parent_id=user.id,
                             student_id=s.id, school_id=user.school_id)
                 .first())
    if not complaint:
        return err('complaint_not_found', 404)
    if complaint.status != 'new':
        return err('cannot_delete_non_new_complaint')
    db.session.delete(complaint)
    db.session.commit()
    return ok(message='complaint_deleted')


# ─── Transportation ───────────────────────────────────────────────────────────

@mobile_api_bp.route('/parent/children/<int:student_id>/transportation', methods=['GET'])
@jwt_required()
@role_required('parent')
def parent_child_transportation(student_id):
    """
    Active transport route assigned to the authenticated parent's child.

    Security:
      • _assert_owns_student() verifies the parent_students junction (parent
        owns the child) AND student.school_id == user.school_id before any
        transport data is accessed. A 404 is returned for unowned children so
        the response does not reveal whether another parent's child exists.
      • The StudentTransport query adds explicit school_id, student_id, and
        status='active' filters. The ORM global tenant scope IS active for
        authenticated mobile requests (jwt_required calls
        set_mobile_request_scope() after token validation), so these explicit
        column filters are defence-in-depth — they must not be removed.
      • The loaded route's school_id is re-verified against the authenticated
        user's school as defense-in-depth against any FK-only trust.
      • No internal IDs, license plates, route internals, or sensitive vehicle
        data are exposed; only driver_name, phone, and vehicle_name are returned.
      • StudentTransport is not year-scoped (no academic_year_id column) — the
        transport assignment is a school-level record, consistent with the web
        transport module.

    200 – child has active transport:
      { "ok": true, "transportation": {"driver_name": "...", "phone": "...", "vehicle_name": "..."} }

    200 – no active transport assignment:
      { "ok": true, "transportation": null }
    """
    user    = g.mobile_user
    student = _assert_owns_student(student_id)

    # Find the student's active transport assignment.
    # Explicit school_id + student_id + status prevents cross-school leakage
    # and excludes inactive/cancelled subscriptions.
    link = (StudentTransport.query
            .execution_options(bypass_tenant_scope=True)
            .filter_by(
                school_id  = user.school_id,
                student_id = student.id,
                status     = 'active',
            )
            .first())

    if not link:
        return ok(transportation=None)

    route = link.route
    # Defense-in-depth: the route must belong to the parent's school.
    # This guards against a StudentTransport row whose route_id FK resolves
    # to a route from a different school (should be impossible by schema but
    # is checked explicitly to fail closed).
    if not route or route.school_id != user.school_id:
        return ok(transportation=None)

    return ok(
        transportation={
            'driver_name':  route.driver_name,
            'phone':        route.driver_phone,
            # vehicle_type is the make/model string (e.g. "تويوتا هايس").
            # vehicle_number is the licence plate — excluded per spec.
            'vehicle_name': route.vehicle_type,
        },
    )


# ─── Transportation — live location (Phase 2) ─────────────────────────────────

@mobile_api_bp.route('/parent/children/<int:student_id>/transportation/live', methods=['GET'])
@jwt_required()
@role_required('parent')
def parent_child_transportation_live(student_id):
    """
    Latest bus location for the authenticated parent's child. Read-only; meant
    to be polled (~10 s) only while the live screen is open.

    Security:
      • _assert_owns_student() — same parent-child + school check as every
        other child endpoint (404 for a child that is not the parent's).
      • The route and trip are reached ONLY through the child's active
        StudentTransport link; no route_id / trip_id / school_id is read from
        the request. Every join is pinned to the parent's school.
      • A trip is shown only while it is active on an active route that is still
        assigned to the trip's driver.
      • Only coordinates + freshness are returned — no driver, user, school or
        other-student data.
      • More than one active route for the child → 409
        ambiguous_transport_assignment (never guess which bus to show).

    ONE joined query after authorization: StudentTransport → TransportRoute
    (active) → LEFT JOIN active TransportTrip. No writes.

    200 { "ok": true, "active": bool, "location": null |
          {"latitude", "longitude", "accuracy", "updated_at", "age_seconds"} }
    age_seconds is computed from the SERVER receive time (location_updated_at).
    """
    user    = g.mobile_user
    student = _assert_owns_student(student_id)

    rows = (db.session.query(TransportRoute.id, TransportTrip.id,
                             TransportTrip.latitude, TransportTrip.longitude,
                             TransportTrip.location_accuracy,
                             TransportTrip.location_updated_at)
            .select_from(StudentTransport)
            .join(TransportRoute, and_(
                TransportRoute.id == StudentTransport.route_id,
                TransportRoute.school_id == StudentTransport.school_id,
                TransportRoute.status == 'active'))
            .outerjoin(TransportTrip, and_(
                TransportTrip.route_id == TransportRoute.id,
                TransportTrip.school_id == TransportRoute.school_id,
                TransportTrip.driver_employee_id == TransportRoute.driver_employee_id,
                TransportTrip.status == 'active'))
            .filter(StudentTransport.school_id == user.school_id,
                    StudentTransport.student_id == student.id,
                    StudentTransport.status == 'active')
            .execution_options(bypass_tenant_scope=True)
            .limit(3)
            .all())

    if len({r[0] for r in rows}) > 1:
        return err('ambiguous_transport_assignment', 409)
    trip = rows[0] if rows else None
    if trip is None or trip[1] is None:
        return ok(active=False, location=None)

    _route_id, _trip_id, lat, lng, accuracy, updated_at = trip
    if lat is None or lng is None or updated_at is None:
        return ok(active=True, location=None)

    age = int((_dt.utcnow() - updated_at).total_seconds())
    return ok(active=True, location={
        'latitude':    lat,
        'longitude':   lng,
        'accuracy':    accuracy,
        'updated_at':  updated_at.replace(tzinfo=timezone.utc).isoformat(),
        'age_seconds': max(age, 0),
    })
