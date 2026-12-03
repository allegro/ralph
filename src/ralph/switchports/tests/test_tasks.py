from unittest.mock import patch

from django.test import TestCase

from ralph.accounts.tests.factories import UserFactory
from ralph.data_center.tests.factories import DataCenterAssetFactory, RackFactory
from ralph.switchports.models import (
    BackendValidationResult,
    DiffEntry,
    RackConfiguration,
    RackSwitchConfiguration,
    RefreshJobStatus,
    SwitchportRefreshJob,
)
from ralph.switchports.models.validation import DiffStamp, SwitchportDiffStatus
from ralph.switchports.sync.tasks import fetch_all_ports_and_make_report, run_rack_refresh
from ralph.switchports.tests.factories import (
    BackendValidationResultFactory,
    DiffEntryFactory,
    DiffStampFactory,
)
from ralph.switchports.tests.helpers import make_interface, make_switch_dto


class _FakeLock:
    def acquire(self, *args, **kwargs):
        return True

    def release(self):
        return None


class _FakeRedis:
    def lock(self, *args, **kwargs):
        return _FakeLock()


class RunRackRefreshTaskTestCase(TestCase):
    def setUp(self):
        self.rack = RackFactory(name="TestRack-AsyncRefresh")
        self.switch_a = DataCenterAssetFactory(hostname="async.sw.a.local")
        self.switch_b = DataCenterAssetFactory(hostname="async.sw.b.local")
        self.server = DataCenterAssetFactory(
            hostname="async-srv.example.com", rack=self.rack, position=3
        )
        self.rack_config, _ = RackConfiguration.objects.get_or_create(rack=self.rack)
        self.sc_a = RackSwitchConfiguration.objects.create(
            rack_configuration=self.rack_config, switch=self.switch_a, label="eth1"
        )
        self.sc_b = RackSwitchConfiguration.objects.create(
            rack_configuration=self.rack_config, switch=self.switch_b, label="eth2"
        )

    def _switch_dto(self, hostname):
        return make_switch_dto(1, [make_interface("0/0/1", remote_name="")], hostname=hostname)

    @patch("ralph.switchports.sync.tasks.django_rq.get_connection")
    @patch("ralph.switchports.sync.tasks.NetmakerSwitchportBackend")
    def test_run_rack_refresh_success(self, MockBackend, mock_conn):
        mock_conn.return_value = _FakeRedis()
        backend = MockBackend.return_value
        backend.refresh_switch.return_value = {"success": True}
        backend.get_switchports.side_effect = lambda hostname, **kw: self._switch_dto(hostname)

        job = SwitchportRefreshJob.objects.create(
            rack_configuration=self.rack_config,
            status=RefreshJobStatus.PENDING,
        )

        with self.settings(SWITCHPORT_REFRESH_MAX_PARALLEL=1):
            run_rack_refresh(self.rack_config.id, job.id)

        job.refresh_from_db()
        self.assertEqual(job.status, RefreshJobStatus.SUCCESS)
        self.assertEqual(job.summary["refreshed_switches"], 2)
        self.assertIsNotNone(job.finished_at)
        # backend refresh triggered per switch, ports pulled into Ralph
        self.assertEqual(backend.refresh_switch.call_count, 2)
        self.assertTrue(BackendValidationResult.objects.filter(switch=self.switch_a).exists())
        self.assertTrue(BackendValidationResult.objects.filter(switch=self.switch_b).exists())

    @patch("ralph.switchports.sync.tasks.django_rq.get_connection")
    @patch("ralph.switchports.sync.tasks.NetmakerSwitchportBackend")
    def test_run_rack_refresh_records_switch_errors(self, MockBackend, mock_conn):
        mock_conn.return_value = _FakeRedis()
        backend = MockBackend.return_value
        backend.refresh_switch.side_effect = Exception("backend down")

        job = SwitchportRefreshJob.objects.create(
            rack_configuration=self.rack_config,
            status=RefreshJobStatus.PENDING,
        )

        with self.settings(SWITCHPORT_REFRESH_MAX_PARALLEL=1):
            run_rack_refresh(self.rack_config.id, job.id)

        job.refresh_from_db()
        self.assertEqual(job.status, RefreshJobStatus.ERROR)
        self.assertEqual(len(job.summary["errors"]), 2)


class FetchAllPortsAndMakeReportTestCase(TestCase):
    def setUp(self):
        self.rack = RackFactory(name="TestRack-Report")
        self.switch = DataCenterAssetFactory(hostname="report.sw.local")
        self.rack_config, _ = RackConfiguration.objects.get_or_create(rack=self.rack)
        RackSwitchConfiguration.objects.create(
            rack_configuration=self.rack_config, switch=self.switch, label="eth1"
        )

    @patch("ralph.switchports.sync.tasks.django_rq.get_connection")
    @patch("ralph.switchports.sync.tasks.NetmakerSwitchportBackend")
    def test_fetches_ports_without_backend_refresh_and_builds_report(self, MockBackend, mock_conn):
        mock_conn.return_value = _FakeRedis()
        backend = MockBackend.return_value
        backend.get_switches.return_value = ["report.sw.local", "unknown.sw.local"]
        backend.get_switchports.return_value = make_switch_dto(
            1, [make_interface("0/0/1")], hostname="report.sw.local"
        )

        with self.settings(SWITCHPORT_REFRESH_MAX_PARALLEL=1):
            summary = fetch_all_ports_and_make_report()

        self.assertEqual(summary["status"], "success")
        self.assertEqual(summary["refreshed_switches"], 1)
        self.assertEqual(summary["netmaker_switches"], 2)
        self.assertEqual(summary["not_in_ralph"], 1)
        backend.refresh_switch.assert_not_called()
        self.assertTrue(
            DiffEntry.objects.filter(
                switch=self.switch,
                label="0/0/1",
                status=SwitchportDiffStatus.NETMAKER_EMPTY,
            ).exists()
        )

    @patch("ralph.switchports.sync.tasks.django_rq.get_connection")
    @patch("ralph.switchports.sync.tasks.NetmakerSwitchportBackend")
    def test_transient_switch_error_preserves_validation_results_and_acks(
        self, MockBackend, mock_conn
    ):
        flaky_switch = DataCenterAssetFactory(hostname="flaky.sw.local")
        RackSwitchConfiguration.objects.create(
            rack_configuration=self.rack_config, switch=flaky_switch, label="eth2"
        )
        old_vr = BackendValidationResultFactory(switch=flaky_switch, port_label="0/0/2")
        acked_entry = DiffEntryFactory(
            switch=flaky_switch,
            label="0/0/2",
            status=SwitchportDiffStatus.RALPH_EMPTY.value,
        )
        stamp = DiffStampFactory(entry=acked_entry, actor=UserFactory())

        mock_conn.return_value = _FakeRedis()
        backend = MockBackend.return_value
        backend.get_switches.return_value = ["report.sw.local", "flaky.sw.local"]

        def get_switchports(hostname):
            if hostname == "flaky.sw.local":
                raise TimeoutError("netmaker timeout")
            return make_switch_dto(1, [make_interface("0/0/1")], hostname=hostname)

        backend.get_switchports.side_effect = get_switchports

        with self.settings(SWITCHPORT_REFRESH_MAX_PARALLEL=1):
            summary = fetch_all_ports_and_make_report()

        self.assertEqual(summary["status"], "error")
        self.assertEqual(summary["refreshed_switches"], 1)
        self.assertEqual(len(summary["errors"]), 1)
        # flaky switch keeps its validation results, diff entries and acks
        self.assertTrue(BackendValidationResult.objects.filter(pk=old_vr.pk).exists())
        self.assertTrue(DiffEntry.objects.filter(pk=acked_entry.pk).exists())
        self.assertTrue(DiffStamp.objects.filter(pk=stamp.pk).exists())
        # healthy switch was refreshed and compared normally
        self.assertTrue(
            DiffEntry.objects.filter(switch=self.switch, label="0/0/1").exists()
        )

    @patch("ralph.switchports.sync.tasks.django_rq.get_connection")
    @patch("ralph.switchports.sync.tasks.NetmakerSwitchportBackend")
    def test_skips_when_already_running(self, MockBackend, mock_conn):
        mock_conn.return_value.lock.return_value.acquire.return_value = False

        summary = fetch_all_ports_and_make_report()

        self.assertEqual(summary, {"status": "locked"})
        MockBackend.return_value.get_switches.assert_not_called()
