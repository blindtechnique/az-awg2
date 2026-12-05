#!/usr/bin/env bash
# Only in a fresh disposable container. Never load or install a built module.
set -euo pipefail
[[ -f /.dockerenv && ! -e /usr/src/amneziawg-1.0.0 && ! -e /etc/dkms/amneziawg.conf ]] || exit 2
patcher=$PWD/patches/kmod-udp-tunnel-sig.py
python3 "$patcher" --install-dkms
for sha in 4569c4c67f3a57414969260cafbbd04694fbaae0 63ed35de3d3f135b17e8eae0b84949e7700303be; do
    src=$(mktemp -d)
    git -C "$src" init -q
    git -C "$src" fetch -q --depth 1 https://github.com/amnezia-vpn/amneziawg-linux-kernel-module.git "$sha"
    git -C "$src" checkout -q --detach "$sha"
    # Simulate apt replacing the entire package source, including dkms.conf.
    cp -a "$src/src" /usr/src/amneziawg-1.0.0
    dkms add -m amneziawg -v 1.0.0
    built=0
    for headers in /lib/modules/*/build; do
        [[ -d "$headers" ]] || continue
        kernel=$(basename "$(dirname "$headers")")
        dkms build -m amneziawg -v 1.0.0 -k "$kernel" || {
            tail -100 /var/lib/dkms/amneziawg/1.0.0/build/make.log
            exit 1
        }
        ko=$(find "/var/lib/dkms/amneziawg/1.0.0/$kernel" -name 'amneziawg.ko*' -print -quit)
        [[ $(modinfo -F vermagic "$ko") == "$kernel "* ]]
        echo "$sha $kernel OK"
        built=$((built + 1))
    done
    (( built > 0 ))
    dkms remove -m amneziawg -v 1.0.0 --all
    mv /usr/src/amneziawg-1.0.0 "$src/after"
done
