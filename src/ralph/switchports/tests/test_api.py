from unittest.mock import patch

from django.contrib.auth.models import Permission
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase

from ralph.accounts.tests.factories import UserFactory

ENQUEUE = "ralph.switchports.report.service.enqueue_fetch_all_ports_and_make_report"


class GenerateSwitchportReportViewTest(APITestCase):
    def setUp(self):
        self.url = reverse("switchport-report-generate")

    def _user_with_permission(self):
        user = UserFactory(is_staff=True)
        user.user_permissions.add(Permission.objects.get(codename="generate_switchport_report"))
        return user

    @patch(ENQUEUE)
    def test_enqueues_report_with_permission(self, mock_enqueue):
        mock_enqueue.return_value.id = "job-1"
        self.client.force_authenticate(self._user_with_permission())

        response = self.client.post(self.url)

        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        self.assertEqual(response.data, {"job_id": "job-1"})
        mock_enqueue.assert_called_once_with()

    @patch(ENQUEUE)
    def test_forbidden_without_permission(self, mock_enqueue):
        self.client.force_authenticate(UserFactory(is_staff=True))

        response = self.client.post(self.url)

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        mock_enqueue.assert_not_called()

    @patch(ENQUEUE)
    def test_unauthenticated(self, mock_enqueue):
        response = self.client.post(self.url)

        self.assertIn(
            response.status_code, (status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN)
        )
        mock_enqueue.assert_not_called()

    @patch(ENQUEUE, side_effect=Exception("redis down"))
    def test_enqueue_failure(self, mock_enqueue):
        self.client.force_authenticate(self._user_with_permission())

        response = self.client.post(self.url)

        self.assertEqual(response.status_code, status.HTTP_503_SERVICE_UNAVAILABLE)

    @patch(ENQUEUE)
    def test_get_not_allowed(self, mock_enqueue):
        self.client.force_authenticate(self._user_with_permission())

        response = self.client.get(self.url)

        self.assertEqual(response.status_code, status.HTTP_405_METHOD_NOT_ALLOWED)
