from import_export import fields, resources

from ralph.data_importer.resources import RalphModelResource
from ralph.switchports.models import DiffEntry


class DiffEntryResource(RalphModelResource):
    ack_by = fields.Field(column_name="ack_by", readonly=True)
    ack_at = fields.Field(column_name="ack_at", readonly=True)

    class Meta:
        model = DiffEntry
        select_related = ("stamp__actor",)

    def dehydrate_ack_by(self, entry):
        stamp = getattr(entry, "stamp", None)
        return stamp.actor.username if stamp else ""

    def dehydrate_ack_at(self, entry):
        stamp = getattr(entry, "stamp", None)
        return stamp.created if stamp else None
