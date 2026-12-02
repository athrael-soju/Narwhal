"""Listening sockets for the bind and native engine tests."""

import socket
from contextlib import contextmanager


@contextmanager
def listener(host, *, v6only=None, port=0, allow_wildcard=False):
    if host in {"0.0.0.0", "::", ""} and not allow_wildcard:
        raise ValueError(f"Wildcard bind requires allow_wildcard=True: {host!r}")
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    with socket.socket(family, socket.SOCK_STREAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if v6only is not None:
            sock.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, v6only)
        sock.bind((host, port))
        sock.listen(1)
        yield sock.getsockname()[1]
