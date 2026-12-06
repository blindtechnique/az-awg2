"""Offline Hiddify 5.9.15 reproducer. Never serve this template to clients."""
import base64
from http.client import HTTPConnection
from http.server import HTTPServer
import json
import os
from pathlib import Path
import subprocess as sp
import threading
import time

import feed
import singbox
import probe
import profiles as p


def candidate(az):
    cfg = singbox.base(az, tag="AntiZapret")
    # The fixture uses a numeric endpoint, so no bootstrap lookup is needed.
    del cfg["outbounds"][0]["domain_resolver"]
    cfg["route"]["default_domain_resolver"] = "az"
    return cfg


def download(cfg):
    title = "Прага тест"

    class Handler(feed.Response):
        def do_GET(self):
            if self.path != "/fixture":
                return self.send_error(404)
            self.send_profile(cfg, "hiddify", 0, dict(az=title, update_hours=1))

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = threading.Thread(target=server.serve_forever)
        worker.start()
        conn = HTTPConnection(*server.server_address, timeout=5)
        try:
            conn.request("GET", "/fixture")
            response = conn.getresponse()
            assert response.status == 200
            assert response.headers["Profile-Title"] == "base64:" + base64.b64encode(title.encode()).decode()
            assert response.headers["Profile-Update-Interval"] == "1"
            return response.read()
        finally:
            conn.close()
            server.shutdown()
            worker.join()


def run(*args):
    # Parser diagnostics can contain an entire configuration.
    return sp.check_output(args, text=True, stderr=sp.PIPE, timeout=20).strip()


def measure(binary, path, imported):
    cfg = json.loads(path.read_bytes())
    # Keep the fixture's other namespaces reachable. Only test traffic enters TUN.
    tun, = (i for i in cfg["inbounds"] if i["type"] == "tun")
    tun.update(interface_name="htun", auto_route=False, auto_redirect=False, strict_route=False)
    cfg["route"]["auto_detect_interface"] = False
    cfg.pop("experimental", None)
    cfg["log"] = {"level": "warn"}
    Path("h-run.json").write_text(json.dumps(cfg))
    env = os.environ.copy()
    if imported:
        # The 5.9.15 builder itself emits legacy DNS strategy fields.
        env["ENABLE_DEPRECATED_LEGACY_DNS_RULE_STRATEGY"] = "true"
    src = "172.19.0.1"
    rule = ["from", src, "table", "708", "priority", "123"]
    with open(path.with_suffix(".log"), "w") as log:
        proc = sp.Popen([binary, "srun", "-c", "h-run.json"], env=env, stdout=log, stderr=sp.STDOUT)
        try:
            for _ in range(100):
                if proc.poll() is not None:
                    raise RuntimeError(f"Hiddify stopped while testing {path}")
                if Path("/sys/class/net/htun").exists() and src in run("ip", "-4", "addr", "show", "htun"):
                    break
                time.sleep(.05)
            else:
                raise TimeoutError("Hiddify TUN")
            run("ip", "route", "add", "default", "dev", "htun", "table", "708")
            run("ip", "rule", "add", *rule)
            try:
                result = {}
                for name in ("blocked.test", "direct.test"):
                    addr, = probe.addresses(probe.lookup(src, "1.1.1.1", name, False))
                    result[name] = run("curl", "--interface", src, "--noproxy", "*", "-fsS",
                                       "--max-time", "10", f"http://{addr}:8080/")
                    print(path, name, addr, "source", result[name], flush=True)
                return result
            finally:
                run("ip", "rule", "del", *rule)
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except sp.TimeoutExpired:
                proc.kill()
                proc.wait()


def exercise(binary, c, u, nets):
    body = download(candidate(p.client(c, u, "az", nets)))
    assert u["az"].encode() in body and u["vpn"].encode() not in body and c["private"].encode() not in body
    raw, built = Path("h-original.json"), Path("h-imported.json")
    raw.write_bytes(body)
    run(binary, "parse", str(raw), "-o", "h-parsed.json")
    # Give the builder the correct remote resolver even if import lost DNS.
    run(binary, "build", "-c", "h-parsed.json", "--tun", "--dns-remote", p.addr(c, "az", 1),
        "-o", str(built))
    az = p.addr(c, "az")
    assert measure(binary, raw, False) == {"blocked.test": az, "direct.test": "93.184.216.1"}
    actual = measure(binary, built, True)
    if actual != {"blocked.test": az, "direct.test": az}:
        raise AssertionError(f"Hiddify import behavior changed, review both routes: {actual}")
    print("Hiddify INCOMPATIBLE as expected: import sends direct.test through AZ. Raw control OK.", flush=True)
