"""AntiZapret profiles for sing-box."""
import hashlib


def base(az, *, pool="198.18.0.0/15", tag="proxy"):
    """Translate only our own classic AZ template, after per-user substitution."""
    outbound = az["outbounds"][0]
    endpoint, = outbound["settings"]["vnext"]
    user, = endpoint["users"]
    reality = outbound["streamSettings"]["realitySettings"]
    resolver = az["dns"]["servers"][0]["address"]
    routes = az["routing"]["rules"][1]["ip"]
    proxy = dict(type="vless", tag=tag, server=endpoint["address"], server_port=endpoint["port"],
                 uuid=user["id"], flow="xtls-rprx-vision", packet_encoding="xudp",
                 domain_resolver=dict(server="bootstrap", strategy="ipv4_only"),
                 tls=dict(enabled=True, server_name=reality["serverName"],
                          utls=dict(enabled=True, fingerprint=reality["fingerprint"]),
                          reality=dict(enabled=True, public_key=reality["password"],
                                       short_id=reality["shortId"])))
    # Recover the domain before matching the addresses returned by AZ.
    dns = dict(final="az",
               servers=[dict(type="local", tag="bootstrap"),
                        dict(type="udp", tag="az", server=resolver, detour=tag),
                        dict(type="fakeip", tag="phone", inet4_range=pool)],
               rules=[dict(inbound=["tun-in"], query_type=["A"], action="route", server="phone",
                           disable_cache=True),
                      dict(inbound=["tun-in"], action="predefined", rcode="NOERROR")])
    rules = [dict(port=53, action="hijack-dns")]
    if az["inbounds"][0].get("sniffing", {}).get("enabled", True):
        rules.append(dict(action="sniff", sniffer=["http", "tls", "quic"]))
    rules.extend([dict(action="resolve", server="az", strategy="ipv4_only"),
                  dict(ip_cidr=["0.0.0.0/32", "::/0"], action="reject"),
                  dict(ip_cidr=routes, action="route", outbound=tag),
                  dict(ip_cidr=["0.0.0.0/0"], action="route", outbound="direct"),
                  dict(action="reject")])
    return dict(log=dict(level="warn"), dns=dns,
                inbounds=[dict(type="tun", tag="tun-in", address=["172.19.0.1/30"], stack="mixed", mtu=1500)],
                outbounds=[proxy, dict(type="direct", tag="direct")],
                route=dict(rules=rules, final=tag))


def mobile_handshake(cfg):
    """Split only the outer REALITY ClientHello on mobile networks."""
    proxy = cfg["outbounds"][0]
    host, port = proxy["server"], proxy["server_port"]
    # In 1.14 the REALITY handshake bypasses the ordinary TLS wrapper.
    # Apply record splitting on a loopback hop pinned to the actual entry.
    proxy.update(server="127.0.0.1", server_port=37861)
    cfg["inbounds"].append(dict(type="direct", tag="hello", network="tcp",
                                listen=proxy["server"], listen_port=proxy["server_port"]))
    # Bootstrap must not resolve the entry through its own AZ tunnel.
    cfg["outbounds"].append(dict(type="direct", tag="entry",
                                 domain_resolver=dict(proxy["domain_resolver"])))
    cfg["route"]["rules"].insert(0, dict(inbound=["hello"], action="route", outbound="entry",
                                         override_address=host, override_port=port,
                                         tls_record_fragment=True))


def config(az, pool, fingerprint="safari", split=True):
    """One complete remote profile for SFA and SFI 1.14."""
    cfg = base(az, pool=pool, tag="AntiZapret")
    cfg["outbounds"][0]["tls"]["utls"]["fingerprint"] = fingerprint
    if split:
        mobile_handshake(cfg)
    # Only the server hostname uses the platform resolver. Application names
    # are recovered from FakeIP and resolved through the AZ tunnel.
    cfg["dns"]["timeout"] = "10s"
    cfg["route"].update(auto_detect_interface=True, default_domain_resolver="az")
    # Capture IPv6 too. The IPv4-only AZ policy rejects it inside the tunnel.
    cfg["inbounds"][0].update(auto_route=True, strict_route=True,
                              address=["172.19.0.1/30", "fdfe:dcba:9876::1/126"])
    # Phones can retain DNS answers across reconnects. Keep mappings separate
    # when switching accounts or changing the local pool.
    identity = cfg["outbounds"][0]["uuid"] + "/" + pool
    # In 1.14 the FakeIP buckets share a file even with different cache_id.
    filename = "az-" + hashlib.sha256(identity.encode()).hexdigest()[:24] + ".db"
    cfg["experimental"] = dict(cache_file=dict(enabled=True, store_fakeip=True, path=filename))
    return cfg
