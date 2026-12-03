from unittest.mock import patch

from django.contrib.auth.models import AnonymousUser, Permission
from django.test import TestCase

from ralph.accounts.tests.factories import UserFactory
from ralph.switchports.report.service import (
    ReportGenerationFailed,
    ReportGenerationNotAllowed,
    can_generate_report,
    request_report_generation,
)

ENQUEUE = "ralph.switchports.report.service.enqueue_fetch_all_ports_and_make_report"


class ReportServiceTest(TestCase):
    def setUp(self):
        self.user = UserFactory(is_staff=True)
        self.allowed_user = UserFactory(is_staff=True)
        self.allowed_user.user_permissions.add(
            Permission.objects.get(codename="generate_switchport_report")
        )

    def test_can_generate_report(self):
        self.assertTrue(can_generate_report(self.allowed_user))
        self.assertTrue(can_generate_report(UserFactory(is_superuser=True)))
        self.assertFalse(can_generate_report(self.user))
        self.assertFalse(can_generate_report(AnonymousUser()))

    @patch(ENQUEUE)
    def test_request_report_generation_enqueues_job(self, mock_enqueue):
        mock_enqueue.return_value.id = "job-1"

        self.assertEqual(request_report_generation(self.allowed_user), "job-1")
        mock_enqueue.assert_called_once_with()

    @patch(ENQUEUE)
    def test_request_report_generation_not_allowed(self, mock_enqueue):
        with self.assertRaises(ReportGenerationNotAllowed):
            request_report_generation(self.user)
        mock_enqueue.assert_not_called()

    @patch(ENQUEUE, side_effect=Exception("redis down"))
    def test_request_report_generation_failed(self, mock_enqueue):
        with self.assertRaises(ReportGenerationFailed):
            request_report_generation(self.allowed_user)
