import logging
from collections.abc import Iterable
from dataclasses import dataclass
from functools import partial

from django.db import transaction

from ralph.switchports.constants import SWITCH_SENTINEL_LABEL
from ralph.switchports.models import (
    BackendValidationResult,
    Port,
    RackSwitchConfiguration,
    RackSwitchConfigurationOverride,
)
from ralph.switchports.models.validation import SwitchportDiffStatus, DiffEntry


@dataclass(frozen=True)
class RalphSnapshot:
    """Ralph-side data needed to compare validation results, loaded in bulk.

    A fixed number of queries no matter how many results are compared.
    """

    validated_switch_ids: frozenset[int]
    switch_ports: dict[tuple[int, str], Port]

    @classmethod
    def load(cls, results: Iterable[BackendValidationResult]) -> "RalphSnapshot":
        switch_ids = {vr.switch_id for vr in results}
        ports = Port.objects.filter(data_center_asset_id__in=switch_ids).with_peers()
        return cls(
            validated_switch_ids=frozenset(_validated_switch_ids(switch_ids)),
            switch_ports={(p.data_center_asset_id, p.label): p for p in ports},
        )

    def is_validated(self, vr: BackendValidationResult) -> bool:
        return vr.switch_id in self.validated_switch_ids

    def switch_port(self, vr: BackendValidationResult) -> Port | None:
        return self.switch_ports.get((vr.switch_id, vr.port_label))


def compare(vr: BackendValidationResult, snapshot: RalphSnapshot | None = None) -> DiffEntry:
    """Check BackendValidationResult and return a new DiffEntry"""
    if snapshot is None:
        snapshot = RalphSnapshot.load([vr])
    new_entry = partial(
        DiffEntry,
        switch=vr.switch,
        label=vr.port_label,
        ralph_asset=None,
        netmaker_asset=None,
    )
    if not snapshot.is_validated(vr):
        return new_entry(status=SwitchportDiffStatus.NOT_VALIDATED.value)

    port = snapshot.switch_port(vr)
    if not port:
        return new_entry(status=SwitchportDiffStatus.PORT_MISSING.value)

    asset = vr.remote_asset
    if not asset:
        return new_entry(status=SwitchportDiffStatus.NETMAKER_EMPTY.value)

    server_port = port.peer()
    if not server_port or not (ralph_server := server_port.data_center_asset):
        return new_entry(
            status=SwitchportDiffStatus.RALPH_EMPTY.value,
            netmaker_asset=asset,
        )

    if ralph_server.id == asset.id:
        return new_entry(
            status=SwitchportDiffStatus.SAME_ASSET.value,
            ralph_asset=ralph_server,
            netmaker_asset=asset,
        )
    else:
        return new_entry(
            status=SwitchportDiffStatus.ASSET_MISMATCH.value,
            ralph_asset=ralph_server,
            netmaker_asset=asset,
        )


def compare_all(skip_switch_ids: Iterable[int] = ()):
    """
    take all validation results and discard those with backend_validation=False as NOT_SYNCED
    the rest - VR
    take all validation results with remote_asset (VRRA)
    take all switch ports (SP)
    take all switch ports connected to other assets (SPRA)
    then:
    (SP ∖ SPRA) ∩ (VR ∖ VRRA) - BOTH_EMPTY
    SPRA ∩ (VR ∖ VRRA) - NETMAKER_EMPTY
    (SP ∖ SPRA) ∩ VRRA - RALPH_EMPTY
    for each asset(spra) and asset(vrra) in SPRA ∩ VRRA:
        spra != vrra - ASSET_MISMATCH
        spra == vrra – SAME_ASSET

    ``skip_switch_ids`` lists switches whose backend refresh failed in this run;
    their existing DiffEntry (and DiffStamp) rows are left untouched.
    """
    skip_ids = set(skip_switch_ids)
    qs = BackendValidationResult.objects.exclude(port_label=SWITCH_SENTINEL_LABEL).select_related(
        "switch", "remote_asset"
    )
    if skip_ids:
        qs = qs.exclude(switch_id__in=skip_ids)
    results = list(qs)
    if not results:
        logging.error("No validation results – exiting to prevent data corruption")
        return
    snapshot = RalphSnapshot.load(results)
    entries: list[DiffEntry] = [compare(vr, snapshot) for vr in results]
    delete_all_unmatched(entries, skip_switch_ids=skip_ids)

    existing_entries: dict[tuple[int, str], DiffEntry] = {
        (e.switch_id, e.label): e
        for e in DiffEntry.objects.exclude(switch_id__in=skip_ids).only(
            "id", "switch_id", "label", "status", "ralph_asset_id", "netmaker_asset_id"
        )
    }
    to_delete: list[int] = []
    to_create: list[DiffEntry] = []
    for entry in entries:
        existing_entry = existing_entries.get((entry.switch_id, entry.label))
        old, new = to_delete_or_create(entry, existing_entry)
        if old is not None:
            to_delete.append(old.pk)
        if new is not None:
            to_create.append(new)

    with transaction.atomic():
        DiffEntry.objects.filter(pk__in=to_delete).delete()
        DiffEntry.objects.bulk_create(to_create)


def delete_all_unmatched(entries: list[DiffEntry], skip_switch_ids: Iterable[int] = ()):
    target_switch_label_pairs: set[tuple[int, str]] = {(e.switch_id, e.label) for e in entries}
    db_entries: dict[tuple[int, str], int] = {
        (switch_id, label): pk
        for switch_id, label, pk in DiffEntry.objects.exclude(
            switch_id__in=skip_switch_ids
        ).values_list("switch_id", "label", "pk")
    }
    to_delete = [db_entries[k] for k in db_entries.keys() - target_switch_label_pairs]
    deleted = DiffEntry.objects.filter(pk__in=to_delete).delete()
    logging.warning("Deleted %s not matched entries", deleted)


def to_delete_or_create(
    entry: DiffEntry, existing_entry: DiffEntry | None
) -> tuple[DiffEntry | None, DiffEntry | None]:
    if _should_create_new(entry, existing_entry):
        if existing_entry is not None:
            return existing_entry, entry
        return None, entry
    return None, None


def _should_create_new(entry: DiffEntry, existing_entry: DiffEntry | None) -> bool:
    if existing_entry is None:
        return True

    if entry.status != existing_entry.status:
        return True

    return entry.status in {
        SwitchportDiffStatus.ASSET_MISMATCH.value,
        SwitchportDiffStatus.SAME_ASSET.value,
    } and (
        entry.netmaker_asset_id != existing_entry.netmaker_asset_id
        or entry.ralph_asset_id != existing_entry.ralph_asset_id
    )


def _validated_switch_ids(switch_ids: set[int]) -> set[int]:
    """Switches validated for at least 1 rack, as a column default or an override

    This can lead to some false positives"""
    column_switches = RackSwitchConfiguration.objects.filter(
        backend_validation=True, switch_id__in=switch_ids
    ).values_list("switch_id", flat=True)
    override_switches = RackSwitchConfigurationOverride.objects.filter(
        rack_switch_configuration__backend_validation=True, switch_id__in=switch_ids
    ).values_list("switch_id", flat=True)
    return set(column_switches) | set(override_switches)
