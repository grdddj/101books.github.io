"""What can happen in the app: `thing.what_happened`."""

from enum import StrEnum


class Event(StrEnum):
    ACTIVITY_VIEWED = "activity.viewed"
    PROBLEM_REPORTED = "problem.reported"
    PROGRESS_SET = "progress.set"
    REPORT_RESOLVED = "report.resolved"
    REPORTS_REFUSED = "reports.refused"
    REPORTS_VIEWED = "reports.viewed"
    REQUEST_FAILED = "request.failed"
    SESSION_CREATED = "session.created"
    SESSION_LOGIN = "session.login"
    SESSION_LOGOUT = "session.logout"
    SESSION_REJECTED = "session.rejected"
    SESSION_UNAUTHENTICATED = "session.unauthenticated"
    STATS_REFUSED = "stats.refused"
    STATS_VIEWED = "stats.viewed"
