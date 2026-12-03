from unittest.mock import patch

from django.contrib.auth.models import Permission
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from ralph.accounts.tests.factories import UserFactory
from ralph.admin.tests.admin_testcase import RalphAdminTestCase
from ralph.switchports.tests.factories import ConnectionFactory, PortFactory

ENQUEUE = "ralph.switchports.report.service.enqueue_fetch_all_ports_and_make_report"


class GenerateSwitchportReportAdminTest(TestCase):
    changelists = ("switchports_port", "switchports_diffentry")

    def _user(self, with_report_permission):
        user = UserFactory(is_staff=True)
        codenames = ["view_port", "view_diffentry"]
        if with_report_permission:
            codenames.append("generate_switchport_report")
        user.user_permissions.add(*Permission.objects.filter(codename__in=codenames))
        return user

    def test_menu_entry_and_enqueue_with_permission(self):
        self.client.force_login(self._user(with_report_permission=True))
        for name in self.changelists:
            with self.subTest(changelist=name), patch(ENQUEUE) as mock_enqueue:
                changelist_url = reverse(f"admin:{name}_changelist")
                generate_url = reverse(f"admin:{name}_generate_switchport_report")

                response = self.client.get(changelist_url)
                self.assertContains(response, "Fetch all ports and make report")
                self.assertContains(response, f'action="{generate_url}"')

                response = self.client.post(generate_url)
                self.assertRedirects(response, changelist_url, fetch_redirect_response=False)
                mock_enqueue.assert_called_once_with()

    def test_no_menu_entry_and_forbidden_without_permission(self):
        self.client.force_login(self._user(with_report_permission=False))
        for name in self.changelists:
            with self.subTest(changelist=name), patch(ENQUEUE) as mock_enqueue:
                response = self.client.get(reverse(f"admin:{name}_changelist"))
                self.assertEqual(response.status_code, 200)
                self.assertNotContains(response, "Fetch all ports and make report")

                response = self.client.post(reverse(f"admin:{name}_generate_switchport_report"))
                self.assertEqual(response.status_code, 403)
                mock_enqueue.assert_not_called()

    def test_get_not_allowed(self):
        self.client.force_login(self._user(with_report_permission=True))
        with patch(ENQUEUE) as mock_enqueue:
            response = self.client.get(
                reverse("admin:switchports_port_generate_switchport_report")
            )
        self.assertEqual(response.status_code, 405)
        mock_enqueue.assert_not_called()

    def test_enqueue_failure_shows_error(self):
        self.client.force_login(self._user(with_report_permission=True))
        with patch(ENQUEUE, side_effect=Exception("redis down")):
            response = self.client.post(
                reverse("admin:switchports_diffentry_generate_switchport_report"), follow=True
            )
        self.assertContains(response, "Failed to start switchport report.")


class PortAdminTest(RalphAdminTestCase):
    url = reverse("admin:switchports_port_changelist")

    def _create_ports(self, count: int):
        """Create connected port pairs plus one unconnected port per pair."""
        for _ in range(count):
            ConnectionFactory()
            PortFactory()

    def _capture_changelist_queries(self) -> CaptureQueriesContext:
        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        return queries

    def test_connected_to_shows_other_port(self):
        port_a, port_b = PortFactory(), PortFactory()
        ConnectionFactory(post_members=[port_a, port_b])

        response = self.client.get(self.url)

        self.assertContains(response, str(port_b))
        self.assertContains(response, str(port_a))

    def test_changelist_query_count_does_not_depend_on_number_of_ports(self):
        self._create_ports(3)
        # warm up per-process caches (content types etc.) so they don't skew counts
        self.client.get(self.url)

        baseline = self._capture_changelist_queries()
        self._create_ports(3)
        doubled = self._capture_changelist_queries()

        self.assertEqual(
            len(baseline),
            len(doubled),
            "Changelist query count grows with number of rows (N+1):\n{}\n\nvs\n\n{}".format(
                "\n".join(q["sql"] for q in baseline.captured_queries),
                "\n".join(q["sql"] for q in doubled.captured_queries),
            ),
        )
