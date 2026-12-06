#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
src=patches/antizapret-awg-integration.sh
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
log() { :; }
err() { :; }
eval "$(sed -n '/^check_base_script()/,/^}$/p' install.sh)"
printf 'echo "Please reboot manually"\n' >"$tmp/setup.sh"
check_base_script "$tmp/setup.sh"
for cmd in reboot '  /sbin/reboot' 'systemctl reboot' 'shutdown -r now'; do
    printf '%s' "$cmd" >"$tmp/setup.sh"
    if check_base_script "$tmp/setup.sh"; then exit 1; fi
done
# Exercise real installer helpers with mock package metadata, without root.
eval "$(sed -n '/^record_kmod_version()/,/^}$/p; /^kmod_pkg_rev()/,/^}$/p; /^resolve_host()/,/^}$/p' "$src")"
AWG_KMOD_STAMP=$tmp/stamp
dpkg-query() {
    case "${!#}" in
        amneziawg-dkms) echo 'installed 1.0.0-0~202611131433+63ed35d~ubuntu24.04.1' ;;
        amneziawg) echo 'installed 1.0.20210914-0~202608130144+ee0f0a9~ubuntu24.04.1' ;;
        *) return 1 ;;
    esac
}
SRC="$tmp" AWG_KMOD_EXPECT=4569c4c record_kmod_version
[[ $(cut -f2 "$AWG_KMOD_STAMP") == 63ed35d ]]
DEST=$tmp AWG_DIR=$tmp
printf '#!/bin/sh\ntest "$1" = endpoint-default && echo new.example.org\n' >"$DEST/client-awg.sh"
chmod +x "$DEST/client-awg.sh"
echo '${SERVER_HOST}' >"$AWG_DIR/server_host"
resolve_host
[[ $(cat "$AWG_DIR/server_host") == new.example.org ]]
# Verify the environment used by the Go build under systemd.
unset HOME GOPATH GOCACHE GOMODCACHE
eval "$(sed -n '/^    export HOME=/,/^    export GOMODCACHE=/p' "$src")"
[[ $HOME == /root && $GOCACHE == /root/.cache/go-build && $GOMODCACHE == /root/go/pkg/mod ]]
! grep -q 'trusted=yes' install.sh
grep -q 'ExecStart=openvpn ' patches/base-install.patch
# Exercise the actual Knot edits in the pinned upstream patch, in a private tree.
sed -n '/^+policy_file=/,/^+sed -i -z /{s/^+//;s|/usr/lib/|usr/lib/|g;p;}' \
    patches/base-install.patch >"$tmp/policy.sh"
(
    cd "$tmp"
    standard=usr/lib/knot-resolver/kres_modules/policy.lua
    multi=usr/lib/aarch64-linux-gnu/knot-resolver/kres_modules/policy.lua
    mkdir -p "$(dirname "$standard")" "$(dirname "$multi")"
    printf 'function policy.PASS(state, _)\nreturn state\nend\n' >"$multi"
    cp "$multi" "$standard"
    dpkg-query() { printf '%s\n' "$multi"; }
    . ./policy.sh
    grep -q 'return nil' "$standard"
    grep -q 'return state' "$multi"
    mv "$standard" old.lua
    . ./policy.sh
    grep -q 'return nil' "$multi"
    dpkg-query() { printf '%s\n' "$multi" "$multi"; }
    if ( . ./policy.sh ) 2>/dev/null; then exit 1; fi
    dpkg-query() { return 1; }
    if ( . ./policy.sh ) 2>/dev/null; then exit 1; fi
)
grep -q '^LimitNOFILE=65536' vless/units.py
bash install.sh --vless-https --host new.example.org --port 9443 --plan >"$tmp/plan"
grep -q 'listen 9443 ssl' "$tmp/plan"
grep -q 'live/new.example.org/fullchain.pem' "$tmp/plan"
grep -q 'access_log off' "$tmp/plan"
grep -q '127.0.0.1:18089/' "$tmp/plan"
for bad in '127.0.0.1' 'bad/example.org' 'bad..example.org' '-bad.example.org'; do
    if bash install.sh --vless-https --host "$bad" --plan 2>/dev/null; then exit 1; fi
done
if bash install.sh --vless-https --host new.example.org --port 80 --plan 2>/dev/null; then exit 1; fi
echo 'alpha installer checks passed'
