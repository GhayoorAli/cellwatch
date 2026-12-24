"""Opens a CAN bus from one channel string.

``can0`` or ``vcan0``          SocketCAN, the real target
``udp:239.74.163.2[:port]``    python-can UDP multicast, for hosts whose kernel has no vcan
``virtual:name``               in-process bus, for unit tests
"""

from typing import Any

import can
from can.typechecking import CanFilter

DEFAULT_UDP_PORT = 43113


def bus_kind(channel: str) -> str:
    if channel.startswith("udp:"):
        return "udp_multicast"
    if channel.startswith("virtual:"):
        return "virtual"
    return "socketcan"


def open_bus(channel: str, filters: list[CanFilter] | None = None) -> can.BusABC:
    kind = bus_kind(channel)
    kwargs: dict[str, Any] = {"interface": kind, "channel": channel}
    if kind == "udp_multicast":
        group, _, port = channel.removeprefix("udp:").partition(":")
        # The frames stay on this machine's link: one hop is the smallest portable limit.
        kwargs |= {
            "channel": group,
            "port": int(port or DEFAULT_UDP_PORT),
            "hop_limit": 1,
            "fd": False,
        }
    elif kind == "virtual":
        kwargs["channel"] = channel.removeprefix("virtual:")
    return can.Bus(can_filters=filters, **kwargs)
