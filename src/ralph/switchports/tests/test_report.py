from urllib.parse import urlencode

import tablib
from django.db import connection
from django.test import RequestFactory, TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from import_export.formats import base_formats

from ralph.accounts.tests.factories import UserFactory
from ralph.admin.sites import ralph_site
from ralph.admin.tests.admin_testcase import RalphAdminTestCase
from ralph.data_center.tests.factories import (
    DataCenterAssetFactory,
    DataCenterAssetFullFactory,
    RackFactory,
)
from ralph.switchports.connections import connect
from ralph.switchports.constants import SWITCH_SENTINEL_LABEL
from ralph.switchports.models import (
    DiffEntry,
    ValidationStatus,
)
from ralph.switchports.models.validation import (
    MISMATCH_STATUSES,
    SwitchportDiffStatus,
    BackendValidationResult,
)
from ralph.switchports.report.diff_detection import RalphSnapshot, compare, compare_all
from ralph.switchports.tests.factories import (
    BackendValidationResultFactory,
    ConnectionFactory,
    DiffEntryFactory,
    DiffStampFactory,
    PortFactory,
    RackSwitchConfigurationFactory,
    RackSwitchConfigurationOverrideFactory,
)


class DiffDetectionTest(TestCase):
    PORT_LABEL = "0/0/10"

    def setUp(self):
        self.rack = RackFactory()
        self.switch = DataCenterAssetFullFactory(rack=self.rack)
        self.server = DataCenterAssetFullFactory(rack=self.rack)
        self.other_server = DataCenterAssetFullFactory(rack=self.rack)
        self.rack_configuration = self.rack.rack_configuration
        self.switch_configuration = RackSwitchConfigurationFactory(
            rack_configuration=self.rack_configuration,
            switch=self.switch,
            label="eth1",
        )

    def validation_result(self, **kwargs) -> BackendValidationResult:
        """BackendValidationResult for the validated switch, port and netmaker asset.

        Without an explicit ``switch`` the factory creates a random asset that has no
        validated rack switch configuration, so ``compare`` would return NOT_VALIDATED.
        """
        defaults = {
            "switch": self.switch,
            "port_label": self.PORT_LABEL,
            "remote_asset": self.server,
        }
        return BackendValidationResultFactory(**{**defaults, **kwargs})

    def connect_switch_port(self, asset):
        switch_port = PortFactory(label=self.PORT_LABEL, data_center_asset=self.switch)
        asset_port = PortFactory(label="eth1", data_center_asset=asset)
        connect(switch_port, asset_port)

    def test_compare_returns_not_validated_when_switch_validation_is_disabled(self):
        self.switch_configuration.backend_validation = False
        self.switch_configuration.save()
        result = compare(self.validation_result())

        self.assertEqual(result.status, SwitchportDiffStatus.NOT_VALIDATED.value)
        self.assertIsNone(result.ralph_asset)
        self.assertIsNone(result.netmaker_asset)

    def test_compare_returns_port_missing(self):
        result = compare(self.validation_result())

        self.assertEqual(result.status, SwitchportDiffStatus.PORT_MISSING.value)
        self.assertIsNone(result.ralph_asset)
        self.assertIsNone(result.netmaker_asset)

    def test_compare_returns_netmaker_empty(self):
        PortFactory(label=self.PORT_LABEL, data_center_asset=self.switch)
        result = compare(
            self.validation_result(
                status=ValidationStatus.PORT_NOT_FOUND.value,
                remote_asset=None,
            )
        )

        self.assertEqual(result.status, SwitchportDiffStatus.NETMAKER_EMPTY.value)
        self.assertIsNone(result.ralph_asset)
        self.assertIsNone(result.netmaker_asset)

    def test_compare_returns_ralph_empty(self):
        PortFactory(label=self.PORT_LABEL, data_center_asset=self.switch)
        result = compare(self.validation_result())

        self.assertEqual(result.status, SwitchportDiffStatus.RALPH_EMPTY.value)
        self.assertIsNone(result.ralph_asset)
        self.assertEqual(result.netmaker_asset, self.server)

    def test_compare_returns_same_asset(self):
        self.connect_switch_port(self.server)
        result = compare(self.validation_result())

        self.assertEqual(result.status, SwitchportDiffStatus.SAME_ASSET.value)
        self.assertEqual(result.ralph_asset, self.server)
        self.assertEqual(result.netmaker_asset, self.server)

    def test_compare_returns_asset_mismatch(self):
        self.connect_switch_port(self.other_server)
        result = compare(self.validation_result())

        self.assertEqual(result.status, SwitchportDiffStatus.ASSET_MISMATCH.value)
        self.assertEqual(result.ralph_asset, self.other_server)
        self.assertEqual(result.netmaker_asset, self.server)

    def test_compare_returns_ralph_empty_when_switch_port_has_many_peers(self):
        switch_port = PortFactory(label=self.PORT_LABEL, data_center_asset=self.switch)
        ConnectionFactory(
            post_members=[
                switch_port,
                PortFactory(data_center_asset=self.server),
                PortFactory(data_center_asset=self.other_server),
            ]
        )

        result = compare(self.validation_result())

        self.assertEqual(result.status, SwitchportDiffStatus.RALPH_EMPTY.value)

    def test_compare_treats_override_switch_as_validated(self):
        override_switch = DataCenterAssetFullFactory(rack=self.rack)
        RackSwitchConfigurationOverrideFactory(
            rack_switch_configuration=self.switch_configuration,
            data_center_asset=self.server,
            switch=override_switch,
        )

        result = compare(self.validation_result(switch=override_switch))

        self.assertEqual(result.status, SwitchportDiffStatus.PORT_MISSING.value)

    def _add_connected_results(self, count: int, start: int):
        for i in range(start, start + count):
            label = f"1/0/{i}"
            self.validation_result(port_label=label)
            switch_port = PortFactory(label=label, data_center_asset=self.switch)
            connect(switch_port, PortFactory(data_center_asset=self.server))

    def _load_snapshot(self):
        results = list(BackendValidationResult.objects.select_related("switch", "remote_asset"))
        with CaptureQueriesContext(connection) as queries:
            snapshot = RalphSnapshot.load(results)
        return results, snapshot, len(queries)

    def test_snapshot_query_count_does_not_depend_on_number_of_results(self):
        self._add_connected_results(2, start=0)
        _, _, baseline = self._load_snapshot()
        self._add_connected_results(4, start=2)
        _, _, more = self._load_snapshot()

        self.assertEqual(baseline, more)

    def test_compare_with_snapshot_makes_no_queries(self):
        self._add_connected_results(3, start=0)
        results, snapshot, _ = self._load_snapshot()

        with CaptureQueriesContext(connection) as queries:
            entries = [compare(vr, snapshot) for vr in results]

        self.assertEqual(len(queries), 0, [q["sql"] for q in queries.captured_queries])
        self.assertEqual(
            {e.status for e in entries}, {SwitchportDiffStatus.SAME_ASSET.value}
        )

    def test_compare_all_creates_entries_and_deletes_unmatched_entries(self):
        validation_result = self.validation_result()
        stale_entry = DiffEntryFactory(
            switch=self.other_server,
            label="stale",
            status=SwitchportDiffStatus.PORT_MISSING.value,
        )

        compare_all()

        entry = DiffEntry.objects.get(
            switch=self.switch,
            label=validation_result.port_label,
        )
        self.assertEqual(entry.status, SwitchportDiffStatus.PORT_MISSING.value)
        self.assertFalse(DiffEntry.objects.filter(id=stale_entry.id).exists())

    def test_compare_all_keeps_entry_when_only_non_asset_status_is_unchanged(self):
        validation_result = self.validation_result()
        existing_entry = DiffEntryFactory(
            switch=self.switch,
            label=validation_result.port_label,
            status=SwitchportDiffStatus.PORT_MISSING.value,
            ralph_asset=self.other_server,
            netmaker_asset=self.server,
        )

        compare_all()

        existing_entry.refresh_from_db()
        self.assertEqual(existing_entry.status, SwitchportDiffStatus.PORT_MISSING.value)
        self.assertEqual(existing_entry.ralph_asset, self.other_server)
        self.assertEqual(existing_entry.netmaker_asset, self.server)

    def test_compare_all_replaces_entry_when_status_changes(self):
        validation_result = self.validation_result()
        existing_entry = DiffEntryFactory(
            switch=self.switch,
            label=validation_result.port_label,
            status=SwitchportDiffStatus.PORT_MISSING.value,
        )
        PortFactory(label=validation_result.port_label, data_center_asset=self.switch)

        compare_all()

        self.assertFalse(DiffEntry.objects.filter(id=existing_entry.id).exists())
        entry = DiffEntry.objects.get(
            switch=self.switch,
            label=validation_result.port_label,
        )
        self.assertEqual(entry.status, SwitchportDiffStatus.RALPH_EMPTY.value)

    def test_compare_all_replaces_entry_when_assets_change(self):
        validation_result = self.validation_result()
        self.connect_switch_port(self.server)
        existing_entry = DiffEntryFactory(
            switch=self.switch,
            label=validation_result.port_label,
            status=SwitchportDiffStatus.SAME_ASSET.value,
            ralph_asset=self.server,
            netmaker_asset=self.other_server,
        )

        compare_all()

        self.assertFalse(DiffEntry.objects.filter(id=existing_entry.id).exists())
        entry = DiffEntry.objects.get(
            switch=self.switch,
            label=validation_result.port_label,
        )
        self.assertEqual(entry.status, SwitchportDiffStatus.SAME_ASSET.value)
        self.assertEqual(entry.netmaker_asset, self.server)

    def test_compare_all_ignores_switch_sentinel(self):
        self.validation_result()
        BackendValidationResultFactory(
            switch=self.switch,
            port_label=SWITCH_SENTINEL_LABEL,
            status=ValidationStatus.SWITCH_NOT_FOUND.value,
            remote_asset=None,
        )

        compare_all()

        self.assertFalse(DiffEntry.objects.filter(label=SWITCH_SENTINEL_LABEL).exists())
        self.assertTrue(
            DiffEntry.objects.filter(switch=self.switch, label=self.PORT_LABEL).exists()
        )

    def test_compare_all_preserves_entries_and_stamps_for_skipped_switches(self):
        skipped_switch = DataCenterAssetFullFactory(rack=self.rack)
        kept_entry = DiffEntryFactory(
            switch=skipped_switch,
            label="0/0/1",
            status=SwitchportDiffStatus.RALPH_EMPTY.value,
        )
        stamp = DiffStampFactory(entry=kept_entry, actor=UserFactory())
        self.validation_result()

        compare_all(skip_switch_ids=[skipped_switch.id])

        self.assertTrue(DiffEntry.objects.filter(pk=kept_entry.pk).exists())
        self.assertTrue(kept_entry.stamp.pk == stamp.pk)
        self.assertTrue(
            DiffEntry.objects.filter(switch=self.switch, label=self.PORT_LABEL).exists()
        )


class SwitchportReportAdminTest(RalphAdminTestCase):
    def setUp(self):
        super().setUp()
        self.switch = DataCenterAssetFactory()

    def admin_url(self, params: dict | None = None):
        url = reverse("admin:switchports_diffentry_changelist")
        if params:
            return url + f"?{urlencode(params)}"
        else:
            return url

    def test_unstamped_is_present(self):
        status = SwitchportDiffStatus.RALPH_EMPTY.value
        _ = DiffEntryFactory(switch=self.switch, status=status)
        qs = self.get_response_queryset(self.admin_url())
        self.assertCountEqual([status], [r.status for r in qs])

    def test_stamped_is_not_present(self):
        status = SwitchportDiffStatus.RALPH_EMPTY.value
        entry = DiffEntryFactory(switch=self.switch, status=status)
        DiffStampFactory(entry=entry, actor=self.user)
        qs = self.get_response_queryset(self.admin_url())
        self.assertQuerySetEqual(qs, [])

    def test_stamped_is_present_if_filter_set_to_all(self):
        status = SwitchportDiffStatus.RALPH_EMPTY.value
        entry = DiffEntryFactory(switch=self.switch, status=status)
        DiffStampFactory(entry=entry, actor=self.user)
        qs = self.get_response_queryset(self.admin_url(params={"stamp": "all"}))
        self.assertEqual(len(qs), 1)

    def test_mismatched_statuses_shown_by_default(self):
        for status, _ in SwitchportDiffStatus.choices:
            DiffEntryFactory(switch=self.switch, status=status)
        qs = self.get_response_queryset(self.admin_url())
        self.assertCountEqual({s for s in MISMATCH_STATUSES}, [r.status for r in qs])

    def _create_fully_populated_entries(self, count: int):
        """Create entries touching every relation rendered on the changelist.

        Each entry has a switch and both assets placed in a rack (links to the
        switchport grid need ``asset.rack``). Every other entry is stamped, so
        both branches of ``ack_by`` (``stamp.actor`` and missing stamp) are hit.
        """
        for i in range(count):
            entry = DiffEntryFactory(
                switch=DataCenterAssetFactory(rack=RackFactory()),
                status=SwitchportDiffStatus.ASSET_MISMATCH.value,
                ralph_asset=DataCenterAssetFactory(rack=RackFactory()),
                netmaker_asset=DataCenterAssetFactory(rack=RackFactory()),
            )
            if i % 2 == 0:
                DiffStampFactory(entry=entry, actor=self.user)

    def _capture_changelist_queries(self, url) -> CaptureQueriesContext:
        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        return queries

    def _export(self, params: dict | None = None) -> tablib.Dataset:
        url = reverse("admin:switchports_diffentry_export")
        if params:
            url += f"?{urlencode(params)}"
        model_admin = ralph_site._registry[DiffEntry]
        request = RequestFactory().get("/")
        request.user = self.user
        formats = model_admin.get_export_formats()
        form = model_admin.get_export_form_class()(
            formats, model_admin.get_export_resource_classes(request)
        )
        data = {"format": str(list(formats).index(base_formats.CSV))}
        data.update(
            {name: "on" for name, f in form.fields.items() if getattr(f, "is_selectable_field", 0)}
        )
        response = self.client.post(url, data)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response["Content-Disposition"].startswith("attachment"))
        return tablib.Dataset().load(response.content.decode("utf-8"), format="csv")

    def test_export_all_link(self):
        response = self.client.get(self.admin_url())
        export_url = reverse("admin:switchports_diffentry_export")
        self.assertContains(response, "Export all")
        self.assertContains(response, f'href="{export_url}?status=all&amp;stamp=all"')

    def test_export_all_contains_every_entry_with_ack(self):
        pending = DiffEntryFactory(
            switch=self.switch, status=SwitchportDiffStatus.SAME_ASSET.value
        )
        acked = DiffEntryFactory(switch=self.switch, status=SwitchportDiffStatus.RALPH_EMPTY.value)
        stamp = DiffStampFactory(entry=acked, actor=self.user)

        dataset = self._export({"status": "all", "stamp": "all"})

        self.assertIn("ack_by", dataset.headers)
        self.assertIn("ack_at", dataset.headers)
        rows = {int(row["id"]): row for row in dataset.dict}
        self.assertCountEqual(rows, [pending.id, acked.id])
        self.assertEqual(rows[acked.id]["ack_by"], self.user.username)
        self.assertEqual(rows[acked.id]["ack_at"], str(stamp.created))
        self.assertEqual(rows[pending.id]["ack_by"], "")
        self.assertEqual(rows[pending.id]["ack_at"], "")

    def test_default_export_respects_default_filters(self):
        DiffEntryFactory(switch=self.switch, status=SwitchportDiffStatus.SAME_ASSET.value)
        acked = DiffEntryFactory(switch=self.switch, status=SwitchportDiffStatus.RALPH_EMPTY.value)
        DiffStampFactory(entry=acked, actor=self.user)
        pending_mismatch = DiffEntryFactory(
            switch=self.switch, status=SwitchportDiffStatus.RALPH_EMPTY.value
        )

        dataset = self._export()

        self.assertEqual([int(row["id"]) for row in dataset.dict], [pending_mismatch.id])

    def test_changelist_query_count_does_not_depend_on_number_of_entries(self):
        url = self.admin_url(params={"status": "all", "stamp": "all"})
        self._create_fully_populated_entries(3)
        # warm up per-process caches (content types etc.) so they don't skew counts
        self.client.get(url)

        baseline = self._capture_changelist_queries(url)
        self._create_fully_populated_entries(3)
        doubled = self._capture_changelist_queries(url)

        self.assertEqual(
            len(baseline),
            len(doubled),
            "Changelist query count grows with number of rows (N+1):\n{}\n\nvs\n\n{}".format(
                "\n".join(q["sql"] for q in baseline.captured_queries),
                "\n".join(q["sql"] for q in doubled.captured_queries),
            ),
        )
