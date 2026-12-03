"""Which machine is this? — the same-host test behind every pid/lock liveness check (#602).

A pid or an ``flock`` only means something on the machine that holds it, so a driver claim
(#313) and a queue claim (#279) both record where they were made. The hostname alone cannot
answer that on macOS: ``socket.gethostname()`` follows the network there (``Craigs-Air`` on
one Wi-Fi, ``craigs-air.lan`` on the next), so a laptop that moved read as a foreign host
and its dead driver's leases were never reclaimed.

Claims therefore carry ``host_id``, the hardware UUID, next to the hostname. Two ids decide
the question outright. When either side has none (a claim written before #602, or a platform
without one) the hostnames are compared with case and home-network suffixes ignored.
"""

from __future__ import annotations

import ctypes
import functools
import socket
import sys
import uuid

#: Suffixes the local network (Bonjour / a home router's DHCP) appends to a bare name. Real
#: domains are NOT stripped: ``web1.east.example`` and ``web1.west.example`` are different
#: machines, and calling them the same would let one steal the other's live leases.
_LOCAL_SUFFIXES = (".local", ".lan", ".home", ".localdomain", ".home.arpa")


class _Timespec(ctypes.Structure):
    _fields_ = [("tv_sec", ctypes.c_long), ("tv_nsec", ctypes.c_long)]


@functools.cache
def machine_id() -> str | None:
    """This Mac's hardware UUID, or ``None`` where no id is available.

    macOS only, on purpose. Linux hostnames do not follow the network, and
    ``/etc/machine-id`` is commonly baked into an image, so containers with separate pid
    namespaces would share it and look like one machine.
    """
    if sys.platform != "darwin":
        return None
    buf = (ctypes.c_ubyte * 16)()
    try:
        rc = ctypes.CDLL(None).gethostuuid(buf, ctypes.byref(_Timespec(1, 0)))
    except (OSError, AttributeError):
        return None
    if rc != 0 or not any(buf):
        return None
    return str(uuid.UUID(bytes=bytes(buf)))


def _normalized(host: str) -> str:
    name = host.strip().rstrip(".").lower()
    for suffix in _LOCAL_SUFFIXES:
        name = name.removesuffix(suffix)
    return name


def is_this_machine(host: str | None, host_id: str | None = None) -> bool:
    """Whether a claim stamped with ``host``/``host_id`` was made on this machine."""
    mine = machine_id()
    if host_id and mine:
        return host_id == mine
    return bool(host) and _normalized(host or "") == _normalized(socket.gethostname())
