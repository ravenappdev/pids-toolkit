"""Plant addresses only: the one place a network connection is opened."""

from __future__ import annotations

import ipaddress
import socket


class Refused(Exception):
    """The address is not on a private network."""


def is_plant(address: str) -> bool:
    ip = ipaddress.ip_address(address.split("%")[0])
    return ip.is_private or ip.is_loopback or ip.is_link_local


def plant_ip(host: str) -> str:
    """Resolve a host and return its address, refusing anything that is not private."""
    try:
        found = {info[4][0] for info in socket.getaddrinfo(host, None)}
    except socket.gaierror as e:
        raise Refused(f"{host} does not resolve: {e}") from None
    for address in found:
        if not is_plant(address):
            raise Refused(f"{host} is {address}, a public address; this toolkit talks to plant addresses only")
    return sorted(found)[0]


def connect(host: str, port: int, timeout: float = 10.0) -> socket.socket:
    """A TCP connection to the vetted address itself, so a name cannot change under us."""
    return socket.create_connection((plant_ip(host), port), timeout=timeout)
