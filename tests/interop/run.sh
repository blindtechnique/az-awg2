#!/usr/bin/env bash
set -euo pipefail
repo=$(cd "$(dirname "$0")/../.." && pwd)
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
checkout() {
    git clone -q --depth 1 --branch "$2" "https://github.com/amnezia-vpn/$1.git" "$work/$2"
    test "$(git -C "$work/$2" rev-parse HEAD)" = "$3"
}
while read -r tag sha; do
    checkout amneziawg-go "$tag" "$sha"
    (cd "$work/$tag" && go build -o "$work/peer-$tag" "$repo/tests/interop/peer.go")
done <<'TAGS'
v3.1.20261116 08fe3d33bbb116be09a6183d02609311b8b0c9e8
v3.1.20260828 b5928efb6ca19f0153958460c3d141f04abc5c2e
v3.0.20260805 08d68cdae27762c3e07f36bbb12d2bad32f81926
TAGS
checkout amneziawg-tools v3.1.20260812 ee0f0a9aa34ff0a0da4b3433b9512781cfe02843
export AWG_TEST_RUN="$work/run"
mkdir "$AWG_TEST_RUN"
make -C "$work/v3.1.20260812/src" RUNSTATEDIR="$AWG_TEST_RUN"
export AWG_TEST_BIN="$work/v3.1.20260812/src/wg"
/usr/bin/timeout 240 /usr/bin/python3 "$repo/tests/interop/test_interop.py" \
    "$work/peer-v3.1.20261116" "$work/peer-v3.1.20260828" "$work/peer-v3.0.20260805"
