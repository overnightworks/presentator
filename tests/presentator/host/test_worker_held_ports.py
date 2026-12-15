"""A server that reuses addresses binds a held port."""

import socket

from tests.support.two_processes import held_ports


def test_a_server_that_reuses_addresses_binds_a_held_port() -> None:
    with held_ports(1) as (port,), socket.socket() as server:
        server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        server.bind(("", port))
        server.listen()
        with socket.create_connection(("127.0.0.1", port), timeout=5):
            pass
