"""Read-only questions about the connection graph used to gate grid edits.

Kept separate from ``strategies`` (which *mutate* the graph) so the view can
ask "who already sits on this switch port?" before deciding whether an edit is a
safe connect or a destructive steal that needs explicit confirmation.
"""

from ralph.data_center.models import DataCenterAsset
from ralph.switchports.models import Port


def switch_port_owner(
    target_switch: DataCenterAsset,
    port_label: str,
    this_asset: DataCenterAsset,
) -> DataCenterAsset | None:
    """Return the asset currently occupying ``target_switch:port_label``.

    Only a *different* asset than ``this_asset`` counts as an owner (a port
    already wired to ``this_asset`` is not a conflict, it is a no-op). Returns
    ``None`` when the switch port does not exist, is unconnected, or is only
    connected to ``this_asset``.
    """
    switch_port = (
        Port.objects.with_peers()
        .filter(label=port_label, data_center_asset=target_switch)
        .first()
    )
    if switch_port is None:
        return None
    # all peers, not just peer(): any foreign asset on the port is a conflict
    for peer in switch_port.peers():
        if peer.data_center_asset_id not in (this_asset.id, target_switch.id):
            return peer.data_center_asset
    return None
