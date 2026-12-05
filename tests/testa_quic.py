"""Offline verification of the bundled TestA Initial (aioquic 1.9.2)."""
import datetime as dt
import hashlib
from pathlib import Path
import sys

from aioquic.buffer import Buffer
from aioquic.quic.configuration import QuicConfiguration
from aioquic.quic.connection import QuicConnection
from aioquic.quic.events import ProtocolNegotiated
from aioquic.quic.packet import pull_quic_header, QuicPacketType
from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

NAME = 'udp-probe.test'


def validator():
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, NAME)])
    now = dt.datetime.now(dt.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
            .public_key(key.public_key()).serial_number(x509.random_serial_number())
            .not_valid_before(now-dt.timedelta(hours=1))
            .not_valid_after(now+dt.timedelta(hours=1))
            .sign(key, hashes.SHA256()))
    cfg = QuicConfiguration(is_client=False, alpn_protocols=['h3'])
    cfg.private_key, cfg.certificate = key, cert
    return cfg


def accepts(data, config):
    header = pull_quic_header(Buffer(data=data))
    server = QuicConnection(configuration=config,
                            original_destination_connection_id=header.destination_cid)
    server.receive_datagram(data, ('127.0.0.1', 33333), now=1.0)
    while True:
        event = server.next_event()
        if event is None:
            return False
        if isinstance(event, ProtocolNegotiated):
            return event.alpn_protocol == 'h3'


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "overlay/bin"))
import client_testa


def main():
    data = client_testa.INITIAL
    header = pull_quic_header(Buffer(data=data))
    if (len(data) != 1200 or header.packet_length != len(data) or header.version != 1
            or header.packet_type != QuicPacketType.INITIAL):
        raise SystemExit("Expected one complete 1200-byte QUIC v1 Initial")
    server = validator()
    damaged = data[:-1] + bytes([data[-1] ^ 1])
    if not accepts(data, server) or accepts(damaged, server):
        raise SystemExit("QUIC authentication or ALPN h3 check failed")
    print("QUIC Initial OK, ALPN h3, SHA256", hashlib.sha256(data).hexdigest())


if __name__ == "__main__":
    main()
