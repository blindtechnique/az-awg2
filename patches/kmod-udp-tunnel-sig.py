#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Adapt each UDP tunnel API independently (upstream #259, #218).

Ubuntu 7.0.0-38 backported the setup change without the release change.
Read each declaration from the target kernel at Kbuild time. Preserve the
upstream version cutoff as a fallback for headers without a declaration.
Accept the original, Ubuntu-aware and older locally patched source layouts.
"""
import os
from pathlib import Path
import re
import sys
import tempfile

HOOK = Path("/usr/local/lib/awg-dkms/build.py")
CONF = Path("/etc/dkms/amneziawg.conf")
OWNER = "# Managed by az-awg2 / awg3 UDP compatibility"
SETUP = "AWG_UDP_TUNNEL_TAKES_SOCK"
RELEASE = "AWG_UDP_RELEASE_TAKES_SOCK"
BLOCK = r"""
# AWG independent UDP declarations
awg_udp_header := $(firstword $(wildcard $(srctree)/include/net/udp_tunnel.h /lib/modules/$(KERNELRELEASE)/build/include/net/udp_tunnel.h))
# 1 = struct sock, 2 = struct socket, 0 = unknown
awg_udp_type = $(shell awk '/void[[:space:]]+$(1)[[:space:]]*/ {seen=1} seen && /struct sock[[:space:]]*[*]/ {print 1; exit} seen && /struct socket[[:space:]]*[*]/ {print 2; exit} seen && /;/ {exit}' "$(awg_udp_header)" 2>/dev/null)
AWG_UDP_TUNNEL_TAKES_SOCK := $(call awg_udp_type,setup_udp_tunnel_sock)
AWG_UDP_RELEASE_TAKES_SOCK := $(call awg_udp_type,udp_tunnel_sock_release)
ccflags-y += -DAWG_UDP_TUNNEL_TAKES_SOCK=$(or $(AWG_UDP_TUNNEL_TAKES_SOCK),0)
ccflags-y += -DAWG_UDP_RELEASE_TAKES_SOCK=$(or $(AWG_UDP_RELEASE_TAKES_SOCK),0)
"""


def write(path, data, mode=0o644):
    if path.is_symlink():
        raise SystemExit(f"Refusing symlink {path}")
    if path.exists() and path.read_text() == data and path.stat().st_mode & 0o777 == mode:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False, mode="w") as f:
        tmp = Path(f.name)
        try:
            f.write(data)
            f.flush()
            os.fchmod(f.fileno(), mode)
            os.fsync(f.fileno())
            f.close()
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)


def patch(root):
    h, k = root / "compat/compat.h", root / "Kbuild"
    text, build = h.read_text(), k.read_text()
    if "ccflags-y" not in build:
        raise SystemExit(f"Unknown Kbuild in {root}")
    if RELEASE not in text:
        # Undo only our earlier single-condition guard, retaining its cutoff.
        text = re.sub(r"/\* awg: форму выбирает сборка.*?AWG_UDP_TUNNEL_TAKES_SOCK == 0 && "
                      r"LINUX_VERSION_CODE < (KERNEL_VERSION\([^)]+\))\)",
                      r"#if LINUX_VERSION_CODE < \1", text, flags=re.S)
        pattern = (r"(?m)^#if LINUX_VERSION_CODE < (KERNEL_VERSION\([\d, ]+\))\n"
                   r"(?:#include <net/udp_tunnel.h>\n)?"
                   r"(?P<ubuntu>#if !\(defined\(UTS_UBUNTU_RELEASE_ABI\)[^\n]*\n)?"
                   r"(?P<setup>#define setup_udp_tunnel_sock\([^\n]*sk->sk_socket[^\n]*)\n"
                   r"(?(ubuntu)#endif\n)"
                   r"(?P<release>#define udp_tunnel_sock_release\([^\n]*sk->sk_socket[^\n]*)\n#endif$")
        def split(m):
            def guard(key, line):
                return (f"#if ({key} == 2) || ({key} == 0 && LINUX_VERSION_CODE < {m[1]})\n"
                        f"{line}\n#endif")
            return ("#include <net/udp_tunnel.h>\n" + guard(SETUP, m["setup"]) + "\n"
                    + guard(RELEASE, m["release"]))
        text, count = re.subn(pattern, split, text)
        if count != 1:
            raise SystemExit(f"Unknown UDP compatibility block in {h}. Review upstream before building")
    if RELEASE not in build:
        build = re.sub(r"(?ms)^# ── awg: форма setup_udp_tunnel_sock .*?^ccflags-y \+= "
                       r"-DAWG_UDP_TUNNEL_TAKES_SOCK=.*?\n", "", build)
        build = build.rstrip() + "\n" + BLOCK
    if any(key not in text or key not in build for key in (SETUP, RELEASE)):
        raise SystemExit("Incomplete UDP compatibility patch")
    write(k, build)
    write(h, text)
    print(f"UDP setup/release compatibility checked in {root}", flush=True)


def install():
    # This override survives replacement of /usr/src by the distribution.
    # Never silently replace an administrator's DKMS policy.
    if CONF.exists() and not CONF.read_text().startswith(OWNER + "\n"):
        raise SystemExit(f"Existing {CONF}. Merge the AWG DKMS override manually")
    if HOOK.exists() and OWNER not in HOOK.read_text():
        raise SystemExit(f"Existing unmanaged {HOOK}")
    write(HOOK, Path(__file__).read_text(), 0o755)
    write(CONF, OWNER + '\nMAKE[0]="' + str(HOOK) + ' --build $kernelver"\n')


if __name__ == "__main__":
    if sys.argv[1:] == ["--install-dkms"]:
        install()
    elif sys.argv[1:2] == ["--build"]:
        kernel = sys.argv[2]
        patch(Path.cwd())
        os.execvp("make", ["make", "-j" + str(min(4, os.cpu_count() or 1)),
                          "-C", "/lib/modules/" + kernel + "/build", "M=" + os.getcwd(),
                          "KERNELRELEASE=" + kernel, *sys.argv[3:], "modules"])
    elif len(sys.argv) == 2:
        patch(Path(sys.argv[1]))
    else:
        sys.exit("Expected AmneziaWG source directory or --install-dkms")
