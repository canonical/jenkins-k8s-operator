# Copyright 2026 Canonical Ltd.
# See LICENSE file for licensing details.

"""Tests for the CI host route used by the Gateway API integration test."""

import pytest

from tests.integration.test_haproxy_route import _interface_for_node_ip


def test_interface_for_node_ip_uses_matching_host_interface():
    interfaces = [
        {
            "ifname": "lo",
            "addr_info": [{"family": "inet", "local": "127.0.0.1"}],
        },
        {
            "ifname": "enp5s0",
            "addr_info": [{"family": "inet", "local": "10.201.0.3"}],
        },
    ]

    assert _interface_for_node_ip("10.201.0.3", interfaces) == "enp5s0"


def test_interface_for_node_ip_rejects_an_address_not_on_the_host():
    with pytest.raises(ValueError, match="not assigned to a host interface"):
        _interface_for_node_ip("10.201.0.99", [{"ifname": "enp5s0", "addr_info": []}])
