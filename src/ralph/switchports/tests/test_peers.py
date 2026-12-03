from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext

from ralph.switchports.models import Port
from ralph.switchports.tests.factories import ConnectionFactory, PortFactory


class PortPeersTest(TestCase):
    def test_unconnected_port_has_no_peers(self):
        port = PortFactory()

        self.assertEqual(port.peers(), [])
        self.assertIsNone(port.peer())

    def test_two_member_connection(self):
        port_a, port_b = PortFactory(), PortFactory()
        ConnectionFactory(post_members=[port_a, port_b])

        self.assertEqual(Port.objects.get(pk=port_a.pk).peers(), [port_b])
        self.assertEqual(Port.objects.get(pk=port_a.pk).peer(), port_b)
        self.assertEqual(Port.objects.get(pk=port_b.pk).peer(), port_a)

    def test_more_than_two_members_peer_is_ambiguous(self):
        port_a, port_b, port_c = PortFactory(), PortFactory(), PortFactory()
        ConnectionFactory(post_members=[port_a, port_b, port_c])

        port = Port.objects.get(pk=port_a.pk)

        self.assertCountEqual(port.peers(), [port_b, port_c])
        self.assertIsNone(port.peer())

    def test_peer_on_the_same_asset_is_returned(self):
        port_a = PortFactory()
        port_b = PortFactory(data_center_asset=port_a.data_center_asset)
        ConnectionFactory(post_members=[port_a, port_b])

        self.assertEqual(Port.objects.get(pk=port_a.pk).peer(), port_b)

    def test_peers_work_without_with_peers(self):
        port_a, port_b = PortFactory(), PortFactory()
        ConnectionFactory(post_members=[port_a, port_b])

        self.assertEqual(Port.objects.all().get(pk=port_a.pk).peer(), port_b)


class WithPeersQueryCountTest(TestCase):
    def _connect_pairs(self, count: int):
        for _ in range(count):
            ConnectionFactory()
            PortFactory()

    def _queries_to_resolve_peers(self) -> int:
        with CaptureQueriesContext(connection) as queries:
            for port in Port.objects.with_peers():
                peer = port.peer()
                if peer is not None:
                    _ = peer.data_center_asset.hostname  # noqa
        return len(queries)

    def test_query_count_does_not_depend_on_number_of_ports(self):
        self._connect_pairs(2)
        baseline = self._queries_to_resolve_peers()
        self._connect_pairs(5)

        self.assertEqual(self._queries_to_resolve_peers(), baseline)
