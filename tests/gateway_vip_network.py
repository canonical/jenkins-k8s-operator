# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Pure helpers for the Gateway VIP integration-test network setup."""

from typing import Any


def interface_for_node_ip(node_ip: str, interfaces: list[dict[str, Any]]) -> str:
    """Find the host interface carrying a Kubernetes node's internal address."""
    matches = {
        interface["ifname"]
        for interface in interfaces
        if any(
            address.get("family") == "inet" and address.get("local") == node_ip
            for address in interface.get("addr_info", [])
        )
    }
    if len(matches) != 1:
        raise ValueError(f"Kubernetes node IP {node_ip} is not assigned to a host interface")
    return matches.pop()
