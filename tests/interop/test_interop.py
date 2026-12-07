"""Run with paths to November 3.1, August 3.1 and legacy 3.0 peer binaries."""
import base64
import importlib
import json
import os
import socket
import tempfile
from pathlib import Path
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'overlay' / 'obfuscation'))
import awg3_obfuscate as gen

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'overlay' / 'bin'))
import client_testa
uapi = importlib.import_module('awg3-uapi')


def request(peer, op, **kwargs):
    print(json.dumps(dict(Op=op, **kwargs)), file=peer.stdin, flush=True)
    return peer.stdout.readline().strip()


def scan_initial(packet):
    """Feed the engine the I1 read from an actual oversized 3.1 QR."""
    import runpy
    export = runpy.run_path(str(Path(client_testa.__file__).with_name("awg-export.py")))
    params = gen.generate(preset="high", random_trailers="on", disable_cookies="on")
    block = client_testa.render(gen.to_interface_block(params), "testa", saved=["I1 = " + packet])
    private, public, psk = (base64.b64encode(os.urandom(32)).decode() for _ in range(3))
    text = (f"[Interface]\nPrivateKey = {private}\nAddress = 10.0.0.2/32\nDNS = 10.0.0.1\n"
            f"MTU = 1280\n# awg-client-preset = testa\n{block}\n\n[Peer]\nPublicKey = {public}\n"
            f"PresharedKey = {psk}\nEndpoint = vpn.example.org:785\nAllowedIPs = 10.0.0.0/24\n"
            "PersistentKeepalive = 15\n")
    routes = ", ".join(f"10.10.{n}.0/24" for n in range(100, 141))
    text = text.replace("AllowedIPs = 10.0.0.0/24", "AllowedIPs = " + routes)
    assert len(text.encode()) > 3698
    with tempfile.TemporaryDirectory() as tmp:
        image = str(Path(tmp) / "client.png")
        assert export["write_qr"](text, image)
        scanned = subprocess.check_output(["zbarimg", "--quiet", "--raw", "-Sdisable", "-Sqrcode.enable", image],
                                          stderr=subprocess.DEVNULL).removesuffix(b"\n").decode()
    value, = [line.split(" = ", 1)[1] for line in scanned.splitlines() if line.startswith("I1 = ")]
    assert "DNS = 10.0.0.1\n" in scanned
    def fields(config):
        parsed = export["parse_conf"](config)
        parsed.pop("raw")
        peer = parsed["peer"]
        peer["AllowedIPs"] = [x.strip() for x in peer["AllowedIPs"].split(",")]
        return parsed
    assert fields(scanned.replace(value, packet)) == fields(text)
    return value


def check_initial(exe, name, from_qr=False):
    """Inspect the first datagram emitted by the engine, before the handshake."""
    original = client_testa.render("", name).split("I1 = ")[1]
    packet = scan_initial(original) if from_qr else original
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.bind(("127.0.0.1", 0))
        sock.settimeout(4)
        with subprocess.Popen([exe], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as peer:
            try:
                peer.stdout.readline()
                config = (f"jc=0\ni1={packet}\npublic_key={os.urandom(32).hex()}\n"
                          f"endpoint=127.0.0.1:{sock.getsockname()[1]}\nallowed_ip=10.0.0.2/32\n")
                assert request(peer, 'set', Config=config) == 'ok'
                assert request(peer, 'send', Src=1, Dst=2, Size=80) == 'ok'
                data = sock.recv(4096)
                assert len(data) == {"testa": 1200, "testb": 128, "testc": 64}[name]
                if name == "testa":
                    assert data == bytes.fromhex(original[5:-1])
                if name == "testb":
                    assert data[2:13] == bytes.fromhex("858000010002000000003e")
                    assert data[13:75].isalnum()
                    assert data[75:].hex() == packet.split("<b 0x")[-1][:-1]
            finally:
                peer.kill()


def check(server, client, preset, trailers=None, cookies=None, *, prefix="probe", ready=None, v2=False, change=False, client_preset=None):
    print(Path(client).name, preset, trailers, cookies, flush=True)
    params = gen.generate(preset=preset, random_trailers=trailers, disable_cookies=cookies)
    if v2:
        params = {k: params[k] for k in gen.IFACE_KEYS_20 if k in params}
    # Optional upstream tools build with RUNSTATEDIR pointing to a private directory.
    tools = os.getenv('AWG_TEST_BIN')
    sockets = Path(os.environ['AWG_TEST_RUN']) / 'amneziawg' if tools else None
    if tools:
        sockets.mkdir(exist_ok=True)
        uapi.RUN_DIRS = (str(sockets),)
    peers = []
    try:
        for exe in (server, client):
            args = [exe]
            if tools:
                args.append(str(sockets / f'{prefix}{len(peers)}.sock'))
            peers.append(subprocess.Popen(args, stdin=subprocess.PIPE,
                                          stdout=subprocess.PIPE, text=True))
        addresses = [p.stdout.readline().split() for p in peers]
        for i, peer in enumerate(peers):
            key, port = addresses[1-i]
            if change and i:
                # Client-only signature packets differ from the server profile.
                params = dict(params, I2=gen.mk_tls_client_hello(1380, "new.example.org"))
            if i and client_preset:
                block = client_testa.render(gen.to_interface_block(params), client_preset)
                internal = {k: v for k, v in params.items() if k.startswith("_")}
                params = dict(line.split(" = ", 1) for line in block.splitlines())
                params.update(internal)
            profile = gen.to_uapi(params)
            if tools:
                iface = f'{prefix}{i}'
                with tempfile.TemporaryDirectory() as tmp:
                    path = Path(tmp) / 'profile'
                    state = dict(line.split('=', 1) for line in uapi.talk(iface, 'get=1\n\n').splitlines() if '=' in line)
                    private = base64.b64encode(bytes.fromhex(state['private_key'])).decode()
                    path.write_text(f"[Interface]\nPrivateKey = {private}\nListenPort = {state['listen_port']}\n"
                                    + gen.to_interface_block(params, v3=bool(i)) + '\n')
                    subprocess.run([tools, 'setconf', iface, path], check=True)
                    extra = [line for line in profile.splitlines()
                             if line.partition('=')[0] in uapi.V3_KEYS]
                    path.write_text('\n'.join(extra))
                    if i == 0:
                        uapi.cmd_set(iface, extra)
                    uapi.cmd_verify(iface, path)
                profile = ''
            config = (profile + f'\npublic_key={key}\nendpoint=127.0.0.1:{port}'
                      f'\nallowed_ip=10.0.0.{2-i}/32\n')
            assert request(peer, 'set', Config=config.lstrip()) == 'ok'
            if trailers or cookies:
                flags = dict(x.split('=') for x in request(peer, 'flags').split())
                assert flags['random_trailers'] == str(int(trailers == 'on'))
                assert flags['disable_cookies'] == str(int(cookies == 'on'))
        if tools:
            # Repeat activation against the real UAPI. Use one temporary PSK
            # on both sides so subsequent UDP traffic checks the applied key.
            import awg_state
            with tempfile.TemporaryDirectory() as tmp:
                d = Path(tmp)
                (d / "awg").symlink_to(Path(tools).resolve())
                env = dict(os.environ, PATH=tmp + os.pathsep + os.environ["PATH"])
                key = subprocess.check_output([tools, "pubkey"], input=private, text=True).strip()
                psk = subprocess.check_output([tools, "genpsk"], text=True).strip()
                (d / "client").write_text(f"[Interface]\nPrivateKey = {private}\nAddress = 10.0.0.2/32\n"
                                          f"[Peer]\nPresharedKey = {psk}\n")
                (d / "server").write_text(f"[Peer]\nPublicKey = {key}\nAllowedIPs = 10.0.0.2/32\n"
                                          f"PresharedKey = {psk}\n")
                subprocess.run([tools, "set", prefix + "1", "peer", subprocess.check_output(
                    [tools, "show", prefix + "0", "public-key"], text=True).strip(),
                    "preshared-key", "/dev/stdin"], input=psk + "\n", text=True, check=True)
                for _ in range(2):
                    subprocess.run([sys.executable, awg_state.__file__, "activate", d / "client",
                                    d / "server", prefix + "0", d / "expiry", "phone", "vpn"],
                                   env=env, check=True)
        if change:
            key, old_port = addresses[0]
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
                probe.bind(("127.0.0.1", 0))
                new_port = probe.getsockname()[1]
            if tools:
                subprocess.run([tools, "set", prefix + "0", "listen-port", str(new_port)], check=True)
                assert subprocess.check_output([tools, "show", prefix + "0", "listen-port"],
                                               text=True).strip() == str(new_port)
            else:
                assert request(peers[0], "set", Config=f"listen_port={new_port}\n") == "ok"
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
                probe.bind(("127.0.0.1", int(old_port)))
            assert request(peers[1], "set", Config=f"public_key={key}\nupdate_only=true\n"
                           f"endpoint=127.0.0.1:{new_port}\n") == "ok"
        if ready is not None:
            ready.wait(timeout=15)
        first = [True, True]
        for size in [64, 512, 1200, 1320, 1380] * 4:
            for i in (1, 0):
                peer = peers[i]
                assert request(peer, 'send', Src=i+1, Dst=2-i, Size=size) == 'ok'
                received = request(peers[1-i], 'recv')
                # Before upstream 7a9b2d2 a pending TUN read can still use
                # pre-configuration S4. Only the old peer's first send may retry.
                if received == 'timeout' and first[i] and i == 1 and client != server:
                    print('  retry first legacy datagram', flush=True)
                    assert request(peer, 'send', Src=i+1, Dst=2-i, Size=size) == 'ok'
                    received = request(peers[1-i], 'recv')
                first[i] = False
                assert received == f'{i+1} {2-i} {size}', received
    finally:
        for peer in peers:
            peer.stdin.close()
            try:
                peer.wait(timeout=2)
            except subprocess.TimeoutExpired:
                peer.kill()
                peer.wait()


if __name__ == '__main__':
    if not __debug__:
        raise SystemExit('Run without Python optimization so assertions are active')
    current, august, legacy = sys.argv[1:]
    for old in (legacy, august, current):
        for preset in ('medium', 'router'):
            check(current, old, preset)
    for name in client_testa.PRESETS:
        print("Client preset", name, flush=True)
        for old in (legacy, august, current):
            check_initial(old, name)
            if name == "testa":
                check_initial(old, name, from_qr=True)
        check(current, legacy, 'router', v2=True, client_preset=name)
        check(current, august, 'medium', 'on', 'on', client_preset=name)
        check(current, current, 'medium', 'on', 'on', client_preset=name)
    for rt in ('off', 'on'):
        for dc in ('off', 'on'):
            check(current, current, 'medium', rt, dc)
    check(current, current, 'medium', 'on', None)
    check(current, current, 'medium', None, 'on')
    check(current, current, 'router', 'on', 'on')
    check(current, current, 'high', 'on', 'on')
    check(current, august, 'medium', 'on', 'on')

    check(current, current, "medium", "on", "on", change=True)
    check(current, august, "medium", "on", "on", change=True)

    # All six endpoints must be configured before the first datagram.
    # The 2.0 case exercises the wire format on Go, without a kernel module.
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    ready = Barrier(3)
    with ThreadPoolExecutor(max_workers=3) as pool:
        jobs = [
            pool.submit(check, current, legacy, 'router', prefix='v2p', ready=ready, v2=True),
            pool.submit(check, current, legacy, 'medium', prefix='v30p', ready=ready),
            pool.submit(check, current, current, 'high', 'on', 'on', prefix='v31p', ready=ready),
        ]
        for job in jobs:
            job.result()
    print('parallel 2.0 + 3.0 + 3.1 OK')
