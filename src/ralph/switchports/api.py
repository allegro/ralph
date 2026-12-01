import logging

from django.urls import re_path
from rest_framework import status
from rest_framework.fields import SerializerMethodField
from rest_framework.response import Response
from rest_framework.views import APIView

from ralph.api import RalphAPISerializer, RalphAPIViewSet, router
from ralph.lib.permissions.api import IsAuthenticated
from ralph.switchports.constants import GENERATE_REPORT_PERMISSION
from ralph.switchports.models import Port, Connection
from ralph.switchports.sync.tasks import enqueue_fetch_all_ports_and_make_report

logger = logging.getLogger(__name__)


class PortSerializer(RalphAPISerializer):
    class Meta:
        model = Port
        fields = "__all__"


class PortViewSet(RalphAPIViewSet):
    queryset = Port.objects.all()
    serializer_class = PortSerializer


class ConnectionSerializer(RalphAPISerializer):
    members = SerializerMethodField()

    class Meta:
        model = Connection
        fields = "__all__"

    def get_members(self, obj):
        return [
            {
                "port_id": member.port.id,
                "port_label": member.port.label,
                "host_id": member.port.data_center_asset.id,
                "hostname": member.port.data_center_asset.hostname,
            }
            for member in obj.members.all()
        ]


class ConnectionViewSet(RalphAPIViewSet):
    queryset = Connection.objects.all().prefetch_related("members__port__data_center_asset")
    serializer_class = ConnectionSerializer
    extended_filter_fields = {"hostname": ["members__port__data_center_asset__hostname"]}


class CanGenerateSwitchportReport(IsAuthenticated):
    def has_permission(self, request, view):
        return super().has_permission(request, view) and request.user.has_perm(
            GENERATE_REPORT_PERMISSION
        )


class GenerateSwitchportReportView(APIView):
    """Enqueue fetching all switch ports from netmaker and rebuilding the report."""

    permission_classes = [CanGenerateSwitchportReport]

    def post(self, request, *args, **kwargs):
        try:
            job = enqueue_fetch_all_ports_and_make_report()
        except Exception:
            logger.exception("Failed to enqueue switchport report")
            return Response(
                {"detail": "Failed to start switchport report."},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        logger.info("Switchport report enqueued by %s (job %s)", request.user, job.id)
        return Response({"job_id": job.id}, status=status.HTTP_202_ACCEPTED)


router.register(r"ports", PortViewSet)
router.register(r"connections", ConnectionViewSet)
urlpatterns = [
    re_path(
        r"^switchport-report/generate/?$",
        GenerateSwitchportReportView.as_view(),
        name="switchport-report-generate",
    ),
]
