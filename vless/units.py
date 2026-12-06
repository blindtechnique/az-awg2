from profiles import addr, listeners

ROOT = "/opt/antizapret-vless/current"
CTL = "/usr/local/bin/az-vless"
ETC = "/etc/antizapret-vless"


def units(c):
    sockets = "\n".join(f"ListenStream=0.0.0.0:{port}" for port in listeners(c))
    return {
        "az-vless-net.service": f"""[Unit]
Description=AntiZapret VLESS private network
After=network-online.target antizapret.service
Wants=network-online.target
[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart={CTL} net-up
ExecStop={CTL} net-down
""",
        "az-vless.service": f"""[Unit]
Description=Isolated AntiZapret Xray
Requires=az-vless-net.service
After=az-vless-net.service
[Service]
DynamicUser=yes
NetworkNamespacePath=/run/netns/az-vless
LoadCredential=config.json:{ETC}/server.json
BindReadOnlyPaths={ETC}/resolv.conf:/etc/resolv.conf
Environment=GODEBUG=netdns=go
ExecStart={ROOT}/xray run -c %d/config.json
Restart=on-failure
RestartSec=3
NoNewPrivileges=yes
ProtectHome=yes
ProtectSystem=strict
CapabilityBoundingSet=
[Install]
WantedBy=multi-user.target
""",
        "az-vless-entry.socket": f"""[Unit]
Description=Public Reality TCP listener
[Socket]
{sockets}
[Install]
WantedBy=sockets.target
""",
        "az-vless-entry.service": f"""[Unit]
Requires=az-vless.service
After=az-vless.service
[Service]
DynamicUser=yes
LimitNOFILE=65536
ExecStart=/usr/lib/systemd/systemd-socket-proxyd {addr(c, 'transit')}:14443
NoNewPrivileges=yes
CapabilityBoundingSet=
""",
        "az-vless-feed.socket": """[Socket]
ListenStream=127.0.0.1:18089
Accept=yes
MaxConnections=16
[Install]
WantedBy=sockets.target
""",
        "az-vless-feed@.service": f"""[Unit]
PartOf=az-vless-feed.socket
[Service]
ExecStart=/usr/bin/python3 -I {ROOT}/feed.py
StandardInput=socket
StandardOutput=socket
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
RuntimeMaxSec=10
""",
        "az-vless-sync.timer": """[Timer]
OnBootSec=8s
OnUnitActiveSec=15s
AccuracySec=1s
[Install]
WantedBy=timers.target
""",
        "az-vless-sync.service": f"""[Unit]
After=antizapret.service
[Service]
Type=oneshot
ExecStart={CTL} sync
""",
    }
