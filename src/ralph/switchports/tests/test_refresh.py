from unittest.mock import MagicMock, patch

import requests
from django.test import TestCase

from ralph.data_center.tests.factories import DataCenterAssetFactory, RackFactory
from ralph.switchports.models import (
    BackendValidationResult,
    RackConfiguration,
    RackSwitchConfiguration,
    ValidationStatus,
)
from ralph.switchports.netmaker.backend import NetmakerSwitchportBackend, SwitchNotFoundError
from ralph.switchports.sync.refresh import refresh_validation_for_rack
from ralph.switchports.tests.helpers import make_interface, make_switch_dto

BACKEND = "ralph.switchports.sync.refresh.NetmakerSwitchportBackend"


class RefreshValidationTestCase(TestCase):
    def setUp(self):
        self.rack = RackFactory(name="TestRack-Validation")
        self.switch = DataCenterAssetFactory(hostname="sw1.dc.example.com")
        self.server = DataCenterAssetFactory(
            hostname="srv1.dc.example.com", rack=self.rack, position=10
        )
        self.rack_config, _ = RackConfiguration.objects.get_or_create(rack=self.rack)
        self.sc_eth1 = RackSwitchConfiguration.objects.create(
            rack_configuration=self.rack_config,
            switch=self.switch,
            label="eth1",
        )

    def _switch_dto(self, ports):
        return make_switch_dto(self.switch.id, ports)

    @patch(BACKEND)
    def test_refresh_creates_validation_results(self, MockBackend):
        MockBackend.return_value.get_switchports.return_value = self._switch_dto(
            [
                make_interface("0/0/10", remote_name="srv1.dc.example.com"),
                make_interface("0/0/11", remote_name=""),
            ]
        )

        summary = refresh_validation_for_rack(self.rack_config)

        self.assertEqual(summary["refreshed_switches"], 1)
        self.assertEqual(summary["ports_processed"], 2)

        # Port 0/0/10 should find server1
        result = BackendValidationResult.objects.get(
            switch=self.switch,
            port_label="0/0/10",
        )
        self.assertEqual(result.status, ValidationStatus.ASSET_FOUND)
        self.assertEqual(result.remote_asset, self.server)
        self.assertEqual(result.remote_hostname, "srv1.dc.example.com")

        # Port 0/0/11 has no remote - PORT_NOT_FOUND
        result_empty = BackendValidationResult.objects.get(
            switch=self.switch,
            port_label="0/0/11",
        )
        self.assertEqual(result_empty.status, ValidationStatus.PORT_NOT_FOUND)

    @patch(BACKEND)
    def test_refresh_skips_switch_with_backend_validation_disabled(self, MockBackend):
        # Stale result that should be cleaned up once validation is disabled
        BackendValidationResult.objects.create(
            switch=self.switch,
            port_label="0/0/10",
            status=ValidationStatus.ASSET_FOUND,
            remote_hostname="stale.example.com",
        )
        self.sc_eth1.backend_validation = False
        self.sc_eth1.save()

        summary = refresh_validation_for_rack(self.rack_config)

        self.assertEqual(summary["skipped_switches"], 1)
        self.assertEqual(summary["refreshed_switches"], 0)
        # Backend must not be queried for a disabled switch
        MockBackend.return_value.get_switchports.assert_not_called()

    @patch(BACKEND)
    def test_refresh_switch_not_found(self, MockBackend):
        MockBackend.return_value.get_switchports.side_effect = SwitchNotFoundError("Not found")

        summary = refresh_validation_for_rack(self.rack_config)

        self.assertEqual(summary["switch_not_found"], 1)
        self.assertEqual(summary["errors"], 0)
        result = BackendValidationResult.objects.get(
            switch=self.switch,
            port_label="__switch__",
        )
        self.assertEqual(result.status, ValidationStatus.SWITCH_NOT_FOUND)

    @patch(BACKEND)
    def test_refresh_transient_error_preserves_existing_results(self, MockBackend):
        existing = BackendValidationResult.objects.create(
            switch=self.switch,
            port_label="0/0/10",
            status=ValidationStatus.ASSET_FOUND,
            remote_hostname="srv1.dc.example.com",
        )
        MockBackend.return_value.get_switchports.side_effect = requests.Timeout("timed out")

        summary = refresh_validation_for_rack(self.rack_config)

        self.assertEqual(summary["errors"], 1)
        self.assertEqual(summary["switch_not_found"], 0)
        self.assertTrue(BackendValidationResult.objects.filter(pk=existing.pk).exists())
        self.assertFalse(
            BackendValidationResult.objects.filter(
                switch=self.switch, port_label="__switch__"
            ).exists()
        )

    @patch(BACKEND)
    def test_refresh_replaces_old_results(self, MockBackend):
        # Create old result
        BackendValidationResult.objects.create(
            switch=self.switch,
            port_label="0/0/99",
            status=ValidationStatus.ASSET_FOUND,
            remote_hostname="old.example.com",
        )

        MockBackend.return_value.get_switchports.return_value = self._switch_dto(
            [make_interface("0/0/10", remote_name="srv1.dc.example.com")]
        )

        refresh_validation_for_rack(self.rack_config)

        # Old result should be gone
        self.assertFalse(BackendValidationResult.objects.filter(port_label="0/0/99").exists())
        # New result should exist
        self.assertTrue(BackendValidationResult.objects.filter(port_label="0/0/10").exists())


class NetmakerBackendGetSwitchportsTestCase(TestCase):
    def _mock_response(self, status_code: int, payload: dict | None = None):
        response = MagicMock(spec=requests.Response)
        response.status_code = status_code
        if status_code >= 400:
            response.raise_for_status.side_effect = requests.HTTPError(response=response)
        if payload is not None:
            response.json.return_value = payload
        return response

    @patch("ralph.switchports.netmaker.backend.requests.get")
    def test_http_404_raises_switch_not_found(self, mock_get):
        mock_get.return_value = self._mock_response(404)
        with self.settings(NETMAKER_HOST="https://nm.local", NETMAKER_TOKEN="tok"):
            with self.assertRaises(SwitchNotFoundError):
                NetmakerSwitchportBackend().get_switchports("missing.sw")

    @patch("ralph.switchports.netmaker.backend.requests.get")
    def test_payload_status_404_raises_switch_not_found(self, mock_get):
        mock_get.return_value = self._mock_response(200, {"success": False, "status": 404})
        with self.settings(NETMAKER_HOST="https://nm.local", NETMAKER_TOKEN="tok"):
            with self.assertRaises(SwitchNotFoundError):
                NetmakerSwitchportBackend().get_switchports("missing.sw")

    @patch("ralph.switchports.netmaker.backend.requests.get")
    def test_http_500_raises_http_error_not_switch_not_found(self, mock_get):
        mock_get.return_value = self._mock_response(500)
        with self.settings(NETMAKER_HOST="https://nm.local", NETMAKER_TOKEN="tok"):
            with self.assertRaises(requests.HTTPError):
                NetmakerSwitchportBackend().get_switchports("flaky.sw")
