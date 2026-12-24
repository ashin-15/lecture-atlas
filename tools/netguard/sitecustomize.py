"""Refuse any socket use beyond loopback and local sockets in the Python processes of a check run."""

import ipaddress
import socket

_LOCAL_NAMES = {"localhost", "localhost.localdomain"}


def _allowed(host) -> bool:
    if isinstance(host, bytes):
        host = host.decode(errors="replace")
    if host in ("", None) or host in _LOCAL_NAMES:
        return True
    try:
        return ipaddress.ip_address(host.split("%")[0]).is_loopback
    except ValueError:
        return False


def _guard_address(sock, address):
    if sock.family in (socket.AF_INET, socket.AF_INET6) and isinstance(address, tuple):
        if not _allowed(address[0]):
            raise ConnectionRefusedError(f"netguard: {address[0]!r} is not loopback")


def _wrap(name):
    original = getattr(socket.socket, name)

    def guarded(self, *args):
        _guard_address(self, args[-1])
        return original(self, *args)

    setattr(socket.socket, name, guarded)


for _name in ("connect", "connect_ex", "sendto"):
    _wrap(_name)

_getaddrinfo = socket.getaddrinfo


def _guarded_getaddrinfo(host, *args, **kwargs):
    if not _allowed(host):
        raise socket.gaierror(f"netguard: {host!r} is not loopback")
    return _getaddrinfo(host, *args, **kwargs)


socket.getaddrinfo = _guarded_getaddrinfo
