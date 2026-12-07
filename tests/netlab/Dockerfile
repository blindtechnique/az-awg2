FROM ubuntu:24.04
RUN apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
    ca-certificates curl dnsmasq-base iproute2 iptables nftables nginx openssl procps \
    python3 python3-pip systemd util-linux && rm -rf /var/lib/apt/lists/*
COPY requirements.txt /tmp/
RUN python3 -m pip install --break-system-packages --ignore-installed --no-cache-dir \
    --require-hashes --only-binary=:all: -r /tmp/requirements.txt
COPY xray sing-box peer /usr/local/bin/
RUN chmod 755 /usr/local/bin/xray /usr/local/bin/sing-box /usr/local/bin/peer \
    && xray version && sing-box version && python3 -c 'import aioquic'
ADD legacy.tar /legacy/
ADD source.tar /src/
WORKDIR /src
ENV AZ_DISPOSABLE_LAB=1 AWG_PEER=/usr/local/bin/peer AZ_TEST_QUIC=1 AZ_TEST_TUN=1 \
    AZ_TEST_SINGBOX=/usr/local/bin/sing-box AZ_LEGACY_DIR=/legacy PYTHONUNBUFFERED=1
