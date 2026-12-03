from django.contrib import messages
from django.http import HttpResponseNotAllowed, HttpResponseRedirect
from django.urls import re_path, reverse
from django.utils.encoding import smart_str
from django.utils.safestring import mark_safe
from django.utils.translation import gettext_lazy as _

from ralph.admin.decorators import register
from ralph.helpers import get_model_view_url_name
from . import connections
from .report import service as report_service
from .models import (
    Port,
    RackSwitchConfigurationOverride,
    SwitchportRefreshJob,
)
from .models.validation import DiffEntry, DiffStamp, SwitchportDiffStatus, MISMATCH_STATUSES
from .resources import DiffEntryResource
from ..admin.filters import ChoicesListFilter
from ..admin.helpers import generate_html_link
from ..admin.mixins import RalphAdmin
from ..data_center.models import DataCenterAsset


class GenerateSwitchportReportAdminMixin:
    """Adds "Fetch all ports and make report" to the changelist "Other actions".

    The entry is shown, and the POST accepted, only for users with the
    ``generate_switchport_report`` permission.
    """

    # RalphAdmin is an import-export admin, which overrides change_list_template
    import_export_change_list_template = "switchports/admin/change_list_generate_report.html"

    def _generate_report_url_name(self, with_namespace=True):
        return get_model_view_url_name(self.model, "generate_switchport_report", with_namespace)

    def get_urls(self):
        # must precede the default urls: admin's catch-all "<path:object_id>/"
        # would otherwise match "generate-report/" as an object id
        return [
            re_path(
                r"^generate-report/$",
                self.admin_site.admin_view(self.generate_report_view),
                name=self._generate_report_url_name(with_namespace=False),
            ),
        ] + super().get_urls()

    def changelist_view(self, request, extra_context=None):
        extra_context = {**(extra_context or {})}
        if report_service.can_generate_report(request.user):
            extra_context["generate_report_url"] = reverse(self._generate_report_url_name())
        return super().changelist_view(request, extra_context)

    def generate_report_view(self, request):
        if request.method != "POST":
            return HttpResponseNotAllowed(["POST"])
        try:
            report_service.request_report_generation(request.user)
        except report_service.ReportGenerationFailed:
            self.message_user(request, _("Failed to start switchport report."), messages.ERROR)
        else:
            self.message_user(
                request,
                _(
                    "Fetching all ports from netmaker started in the background. "
                    "The report will be refreshed when it finishes."
                ),
                messages.SUCCESS,
            )
        return HttpResponseRedirect(reverse(get_model_view_url_name(self.model, "changelist")))


@register(RackSwitchConfigurationOverride)
class RackSwitchConfigurationOverrideAdmin(RalphAdmin):
    list_display = ("rack_switch_configuration", "data_center_asset", "switch")
    list_filter = ("rack_switch_configuration__label",)
    raw_id_fields = ("rack_switch_configuration", "data_center_asset", "switch")
    search_fields = (
        "data_center_asset__hostname",
        "data_center_asset__barcode",
        "switch__hostname",
        "switch__barcode",
    )


@register(SwitchportRefreshJob)
class SwitchportRefreshJobAdmin(RalphAdmin):
    list_display = ("rack_configuration", "status", "started_at", "finished_at")
    list_filter = ("status",)
    search_fields = ("rack_configuration__rack__name",)
    readonly_fields = (
        "rack_configuration",
        "status",
        "started_at",
        "finished_at",
        "summary",
        "error",
        "created",
        "modified",
    )

    def has_add_permission(self, request):
        return False


@register(Port)
class PortAdmin(GenerateSwitchportReportAdminMixin, RalphAdmin):
    list_display = ("label", "data_center_asset", "connected_to")
    list_filter = ("data_center_asset",)
    raw_id_fields = ("data_center_asset",)
    search_fields = (
        "label",
        "data_center_asset__hostname",
        "data_center_asset__barcode",
    )
    actions = ("connect",)

    def get_queryset(self, request):
        return super().get_queryset(request).select_related("data_center_asset").with_peers()

    def connected_to(self, obj):
        return ", ".join(str(peer) for peer in obj.peers()) or "-"

    def connect(self, request, queryset):
        if queryset.count() != 2:
            self.message_user(request, "Please select exactly 2 ports to connect.", level="error")
            return
        try:
            connections.connect(*queryset[:])
        except:  # noqa
            self.message_user(request, "Failed to connect ports", level="error")


class SwitchportDiffStatusFilter(ChoicesListFilter):
    """Filter diff entries by status. Mismatched only by default"""

    title = "status"
    parameter_name = "status"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._choices_list = [
            ("mismatch", _("Mismatched")),
            ("all", _("All")),
            *[(status.value, status.label) for status in SwitchportDiffStatus],
        ]

    def choices(self, cl):
        for lookup, title in self.choices_list:
            yield {
                "selected": smart_str(lookup) == self.value(),
                "value": lookup,
                "display": title,
                "parameter_name": self.field_path,
            }

    def queryset(self, request, queryset):
        value = self.value()

        if not value or value == "mismatch":
            return queryset.filter(status__in=MISMATCH_STATUSES)

        if value == "all":
            return queryset

        statuses = value.split(",")

        return queryset.filter(status__in=statuses)


class SwitchportDiffStampFilter(ChoicesListFilter):
    """Filter diff entries by stamp. Unstamped only by default"""

    title = _("Processed")
    parameter_name = "stamp"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # otherwise title would be set from verbose_name
        self.title = SwitchportDiffStampFilter.title
        self._choices_list = [("no", _("Pending")), ("yes", _("Acknowledged")), ("all", _("All"))]

    def choices(self, cl):
        for lookup, title in self.choices_list:
            yield {
                "selected": smart_str(lookup) == self.value(),
                "value": lookup,
                "display": title,
                "parameter_name": self.field_path,
            }

    def queryset(self, request, queryset):
        if self.value() == "yes":
            return queryset.filter(stamp__isnull=False)
        elif self.value() == "all":
            return queryset

        return queryset.filter(stamp__isnull=True)


@register(DiffEntry)
class SwitchportReportAdmin(GenerateSwitchportReportAdminMixin, RalphAdmin):
    list_display = [
        "id",
        "_switch",
        "_port",
        "status",
        "_ralph_asset",
        "_netmaker_asset",
        "ack_by",
    ]
    list_select_related = [
        "switch",
        "ralph_asset__rack",
        "netmaker_asset__rack",
        "stamp__actor",
    ]
    list_filter = (
        ("status", SwitchportDiffStatusFilter),
        ("stamp", SwitchportDiffStampFilter),
    )
    readonly_fields = [
        "switch",
        "label",
        "status",
        "ralph_asset",
        "netmaker_asset",
        "created",
        "modified",
    ]
    actions = ("stamp_entries", "unstamp_entries")
    redirect_to_detail_view_if_one_search_result = False
    ordering = (
        "-modified",
        "-created",
    )
    import_enabled = False
    resource_classes = [DiffEntryResource]
    import_export_change_list_template = "switchports/admin/diffentry_change_list.html"

    def ack_by(self, obj):
        return None if obj.stamp is None else obj.stamp.actor.username

    def has_add_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def has_ack_permission(self, request, obj=None):
        return request.user.has_perm("switchports.add_diffstamp")

    def stamp_entries(self, request, queryset):
        DiffStamp.objects.bulk_create(
            [DiffStamp(entry=entry, actor=request.user) for entry in queryset],
            ignore_conflicts=True,
        )

    stamp_entries.short_description = _("Acknowledge entries")
    stamp_entries.allowed_permissions = ["ack"]

    def unstamp_entries(self, request, queryset):
        DiffStamp.objects.filter(entry__in=queryset).delete()

    unstamp_entries.short_description = _("Unacknowledge entries")
    unstamp_entries.allowed_permissions = ["ack"]

    @mark_safe
    def _switch(self, obj):
        url = reverse("admin:data_center_datacenterasset_ports", args=(obj.switch.id,))
        return generate_html_link(url, str(obj.switch))

    _switch.short_description = _("Switch")

    def _port(self, obj):
        return obj.label

    _port.short_description = _("Port")

    def _link_to_grid(self, asset: DataCenterAsset):
        if asset and asset.rack:
            grid_url = reverse("admin:data_center_rack_switchport-grid", args=(asset.rack.id,))
            if barcode := getattr(asset, "barcode", None):
                return generate_html_link(grid_url + f"?highlight={barcode}", str(asset))
            return generate_html_link(grid_url, str(asset))
        return "&dash;"

    @mark_safe
    def _ralph_asset(self, obj):
        return self._link_to_grid(obj.ralph_asset)

    _ralph_asset.short_description = _("Ralph Asset")

    @mark_safe
    def _netmaker_asset(self, obj):
        return self._link_to_grid(obj.netmaker_asset)

    _netmaker_asset.short_description = _("Netmaker Asset")
