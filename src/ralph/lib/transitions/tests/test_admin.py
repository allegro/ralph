# -*- coding: utf-8 -*-
from unittest import mock

from django.contrib.messages import get_messages
from django.urls import reverse
from django.utils.safestring import SafeData

from ralph.lib.transitions.tests import TransitionTestCase
from ralph.tests.mixins import ClientMixin, ReloadUrlsMixin
from ralph.tests.models import Order, OrderStatus


class TransitionAdminTest(ClientMixin, ReloadUrlsMixin, TransitionTestCase):
    def setUp(self):
        super().setUp()
        self.reload_urls()

    def test_url_for_transition(self):
        _, transition, _ = self._create_transition(Order, "test")
        order = Order.objects.create()
        reverse(
            "admin:tests_order_transition",
            args=(
                order.pk,
                transition.pk,
            ),
        )

    def test_should_save_attachment_url_in_session(self):
        _, transition, _ = self._create_transition(
            Order,
            "packing",
            ["pack"],
            source=[OrderStatus.new.id],
            target=OrderStatus.to_send.id,
        )
        order = Order.objects.create()
        transition_url = reverse(
            "admin:tests_order_transition",
            args=(
                order.pk,
                transition.pk,
            ),
        )
        self.login_as_user()
        self.assertFalse(self.client.session.get("attachments_to_download"))
        self.client.post(transition_url)
        self.assertTrue(self.client.session.get("attachments_to_download"))

    def test_custom_template_for_transition(self):
        _, transition, _ = self._create_transition(
            Order, "custom template test", template_name="test.html"
        )

    def test_success_url_should_redirect(self):
        success_url = "http://test.com/foo/bar/"
        _, transition, _ = self._create_transition(
            Order,
            "packing",
            ["pack"],
            source=[OrderStatus.new.id],
            target=OrderStatus.to_send.id,
            success_url=success_url,
        )
        order = Order.objects.create()
        transition_url = reverse(
            "admin:tests_order_transition",
            args=(
                order.pk,
                transition.pk,
            ),
        )
        self.login_as_user()
        response = self.client.post(transition_url)
        self.assertEqual(response.url, success_url)

    def test_invalid_objects_message_escapes_markup(self):
        _, transition, _ = self._create_transition(
            Order,
            "<b>send</b>",
            source=[OrderStatus.to_send.id],
            target=OrderStatus.sended.id,
        )
        order = Order.objects.create()
        transition_url = reverse(
            "admin:tests_order_transition",
            args=(order.pk, transition.pk),
        )
        self.login_as_user()

        with mock.patch.object(Order, "__str__", lambda self: "<img src=x>"):
            response = self.client.get(transition_url)

        error = [m.message for m in get_messages(response.wsgi_request)][-1]
        self.assertIsInstance(error, SafeData)
        self.assertEqual(
            error,
            "Transition &lt;b&gt;send&lt;/b&gt; is not allowed for objects<br>"
            '<ul><li><a href="{}">&lt;img src=x&gt;</a> - wrong source status'
            "</li></ul>".format(order.get_absolute_url()),
        )
