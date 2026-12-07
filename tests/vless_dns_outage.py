"""Offline DNS failure probes shared by the Xray and sing-box phone fixtures."""
from concurrent.futures import ThreadPoolExecutor
import subprocess
import time


DIRECT = "93.184.216.35"


def request(ip, socks):
    proxy = ["--noproxy", "", "--socks5-hostname", "127.0.0.1:10808"] if socks else ["--noproxy", "*"]
    start = time.monotonic()
    result = subprocess.run(["curl", "-fsS", "--max-time", "22", *proxy, f"http://{ip}:8080/"],
                            text=True, capture_output=True)
    return result.returncode, result.stdout.strip(), time.monotonic() - start


def outage(label, lookup, direct_source, *, socks):
    # Each request opens a new connection. Only warm.test has a cached real A record.
    # Both other names look ordinary to the simulated ISP. AZ protects fallback.test.
    targets = {"literal": DIRECT, "warm": lookup("warm.test"),
               "cold": lookup("cold.direct.test"), "protected": lookup("fallback.test")}
    with ThreadPoolExecutor(max_workers=len(targets)) as workers:
        results = dict(zip(targets, workers.map(lambda ip: request(ip, socks), targets.values())))
    for name, (code, source, elapsed) in results.items():
        print(f"{label} {name}: curl={code} source={source or '-'} {elapsed:.2f}s", flush=True)
    for name in ("literal", "warm"):
        assert results[name][:2] == (0, direct_source), (label, name, results[name])
    for name in ("cold", "protected"):
        code, source, _ = results[name]
        assert code and not source, (label, name, results[name])
    return targets, results
