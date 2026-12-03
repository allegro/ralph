"""Switchport report use cases.

Single entry point for the "fetch all ports and make report" use case, shared
by every interface (admin, REST API), so the permission rule and the way the
work is scheduled are defined in exactly one place. Interfaces only translate
the outcome (or the exceptions below) into their own responses.
"""

import logging

from django.core.exceptions import PermissionDenied

from ralph.switchports.sync.tasks import enqueue_fetch_all_ports_and_make_report

logger = logging.getLogger(__name__)

GENERATE_REPORT_PERMISSION = "switchports.generate_switchport_report"


class ReportGenerationNotAllowed(PermissionDenied):
    """User is not allowed to generate the switchport report."""


class ReportGenerationFailed(Exception):
    """Report generation could not be scheduled."""


def can_generate_report(user) -> bool:
    return user.is_authenticated and user.has_perm(GENERATE_REPORT_PERMISSION)


def request_report_generation(user) -> str:
    """Schedule fetching all ports from netmaker and rebuilding the report.

    Returns the id of the background job.
    """
    if not can_generate_report(user):
        raise ReportGenerationNotAllowed
    try:
        job = enqueue_fetch_all_ports_and_make_report()
    except Exception as e:
        logger.exception("Failed to enqueue switchport report")
        raise ReportGenerationFailed from e
    logger.info("Switchport report enqueued by %s (job %s)", user, job.id)
    return job.id
