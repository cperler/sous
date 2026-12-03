"""The same-machine test behind driver and queue claims (#602)."""

from __future__ import annotations

import socket
import sys
import uuid

import pytest

from orchestrator import host_identity
from orchestrator.host_identity import is_this_machine, machine_id


@pytest.mark.parametrize(
    ("host", "current", "same"),
    [
        ("Craigs-Air", "craigs-air.lan", True),  # the pair from the issue
        ("craigs-air.local", "Craigs-Air", True),
        ("craigs-air.home.arpa", "craigs-air.lan", True),
        ("box", "box", True),
        ("box-1", "box-2", False),
        # Real domains distinguish machines; folding them would steal live leases.
        ("web1.east.example", "web1.west.example", False),
        ("", "", False),
        (None, "box", False),
    ],
)
@pytest.mark.parametrize(("claim_id", "my_id"), [(None, None), (None, "m1"), ("m1", None)])
def test_hostnames_decide_when_either_side_has_no_id(
    monkeypatch, host, current, same, claim_id, my_id
) -> None:
    monkeypatch.setattr(host_identity, "machine_id", lambda: my_id)
    monkeypatch.setattr(socket, "gethostname", lambda: current)
    assert is_this_machine(host, claim_id) is same


def test_machine_ids_override_the_hostname(monkeypatch) -> None:
    monkeypatch.setattr(host_identity, "machine_id", lambda: "m1")
    monkeypatch.setattr(socket, "gethostname", lambda: "macbook-air.local")
    assert is_this_machine("anything-else", "m1")
    # Two Macs left on the same default name are still two machines.
    assert not is_this_machine("macbook-air.local", "m2")


@pytest.mark.skipif(sys.platform != "darwin", reason="hardware UUID is macOS-only")
def test_machine_id_on_macos_is_a_stable_uuid() -> None:
    first = machine_id()
    machine_id.cache_clear()
    assert first is not None and uuid.UUID(first).int != 0
    assert machine_id() == first


def test_no_machine_id_off_macos(monkeypatch) -> None:
    monkeypatch.setattr(sys, "platform", "linux")
    machine_id.cache_clear()
    try:
        assert machine_id() is None
    finally:
        machine_id.cache_clear()
