"""Optional offline QUIC stream echo over the generated Xray SOCKS5 UDP path."""
import asyncio
import socket
import time
from aioquic.asyncio import serve
from aioquic.quic.configuration import QuicConfiguration
from aioquic.quic.connection import QuicConnection
from aioquic.quic.events import StreamDataReceived


async def echo(reader, writer):
    writer.write(await reader.read())
    writer.write_eof()


async def server():
    cfg = QuicConfiguration(is_client=False, alpn_protocols=["echo"])
    cfg.load_cert_chain("cert", "key")
    await serve("0.0.0.0", 443, configuration=cfg,
                stream_handler=lambda r, w: asyncio.create_task(echo(r, w)))
    await asyncio.Event().wait()


def exchange(host):
    with socket.create_connection(("127.0.0.1", 10808), timeout=5) as control:
        control.sendall(bytes([5, 1, 0]))
        assert control.recv(2) == bytes([5, 0])
        control.sendall(bytes([5, 3, 0, 1, 0, 0, 0, 0, 0, 0]))
        reply = control.recv(10)
        assert reply[:2] == bytes([5, 0])
        relay = ("127.0.0.1", int.from_bytes(reply[-2:], "big"))
        prefix = bytes([0, 0, 0, 1]) + socket.inet_aton(host) + (443).to_bytes(2, "big")
        cfg = QuicConfiguration(is_client=True, alpn_protocols=["echo"], server_name="lab.test", cafile="cert")
        q = QuicConnection(configuration=cfg)
        q.connect((host, 443), now=time.monotonic())
        q.send_stream_data(0, b"az-vless", end_stream=True)
        deadline = time.monotonic() + 10
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.settimeout(.1)
            while time.monotonic() < deadline:
                for data, _ in q.datagrams_to_send(now=time.monotonic()):
                    sock.sendto(prefix + data, relay)
                try:
                    data = sock.recv(65535)
                    q.receive_datagram(data[10:], (host, 443), now=time.monotonic())
                except TimeoutError:
                    if q.get_timer() is not None and q.get_timer() <= time.monotonic():
                        q.handle_timer(now=time.monotonic())
                while (event := q.next_event()) is not None:
                    if isinstance(event, StreamDataReceived) and event.data == b"az-vless":
                        return
        raise AssertionError("No QUIC echo")


if __name__ == "__main__":
    asyncio.run(server())
