"""Tests for the host HTTP checks over TLS."""

from __future__ import annotations

import datetime
import http.server
import ipaddress
import ssl
import threading
from collections.abc import Iterator
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from narwhal.deployment import host_http


def certificate(
    directory: Path, name: str, san: x509.GeneralName | None = None
) -> tuple[Path, Path]:
    """Write a self-signed certificate, for 127.0.0.1 by default: alone, and with its key."""
    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    now = datetime.datetime.now(datetime.UTC)
    signed = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=1))
        .not_valid_after(now + datetime.timedelta(hours=1))
        .add_extension(
            x509.SubjectAlternativeName([san or x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]),
            critical=False,
        )
        .sign(key, hashes.SHA256())
    )
    public = signed.public_bytes(serialization.Encoding.PEM)
    private = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    alone, combined = directory / f"{name}.crt", directory / f"{name}.pem"
    alone.write_bytes(public)
    combined.write_bytes(public + private)
    return alone, combined


class Ready(http.server.BaseHTTPRequestHandler):
    """Handler that returns HTTP 200 for every GET."""

    def do_GET(self) -> None:
        """Return HTTP 200."""
        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *args: object) -> None:
        """Drop the access log."""


def serve(tmp_path: Path, san: x509.GeneralName | None = None) -> Iterator[tuple[str, Path]]:
    """Serve TLS on a loopback port: yields the URL of /ready and the certificate file."""
    alone, combined = certificate(tmp_path, "served", san)
    server = http.server.HTTPServer(("127.0.0.1", 0), Ready)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(combined)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"https://127.0.0.1:{server.server_port}/ready", alone
    server.shutdown()
    server.server_close()


@pytest.fixture
def served(tmp_path: Path) -> Iterator[tuple[str, Path]]:
    """URL of a local TLS server and the PEM file of its certificate."""
    yield from serve(tmp_path)


@pytest.fixture
def named(tmp_path: Path) -> Iterator[tuple[str, Path]]:
    """URL of a local TLS server whose certificate names only lb.example, and the certificate."""
    yield from serve(tmp_path, x509.DNSName("lb.example"))


def test_wait_trusts_the_certificate_file_it_is_given(served):
    url, trusted = served

    assert host_http.wait(url, 5, str(trusted)) == 0


def test_wait_refuses_a_server_with_another_certificate(served, tmp_path, capsys):
    url, _ = served
    other, _ = certificate(tmp_path, "other")

    assert host_http.wait(url, 1, str(other)) == 1
    assert "certificate verify failed" in capsys.readouterr().err


def test_wait_refuses_a_certificate_for_another_host_name(served):
    url, trusted = served

    assert host_http.wait(url.replace("127.0.0.1", "localhost"), 1, str(trusted)) == 1


def test_wait_connects_to_the_bind_address_and_verifies_the_url_host(named):
    url, trusted = named
    port = url.split(":")[2].split("/")[0]

    found = host_http.wait(f"https://lb.example:{port}/ready", 5, str(trusted), f"127.0.0.1:{port}")

    assert found == 0


def test_wait_at_a_bind_address_refuses_a_certificate_without_the_url_host(named, capsys):
    url, trusted = named
    port = url.split(":")[2].split("/")[0]

    found = host_http.wait(
        f"https://other.example:{port}/ready", 1, str(trusted), f"127.0.0.1:{port}"
    )

    assert found == 1
    assert "other.example" in capsys.readouterr().err
