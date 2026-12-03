from django.urls import re_path
from rest_framework import status
from rest_framework.fields import SerializerMethodField
from rest_framework.response import Response
from rest_framework.views import APIView

from ralph.api import RalphAPISerializer, RalphAPIViewSet, router
from ralph.lib.permissions.api import IsAuthenticated
from ralph.switchports.models import Port, Connection
from ralph.switchports.report import service as report_service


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


class GenerateSwitchportReportView(APIView):
    """Enqueue fetching all switch ports from netmaker and rebuilding the report."""

    # the report permission itself is enforced by the report service
    # (ReportGenerationNotAllowed is a PermissionDenied, DRF turns it into 403)
    permission_classes = [IsAuthenticated]

    def post(self, request, *args, **kwargs):
        try:
            job_id = report_service.request_report_generation(request.user)
        except report_service.ReportGenerationFailed:
            return Response(
                {"detail": "Failed to start switchport report."},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        return Response({"job_id": job_id}, status=status.HTTP_202_ACCEPTED)


router.register(r"ports", PortViewSet)
router.register(r"connections", ConnectionViewSet)
urlpatterns = [
    re_path(
        r"^switchport-report/generate/?$",
        GenerateSwitchportReportView.as_view(),
        name="switchport-report-generate",
    ),
]
