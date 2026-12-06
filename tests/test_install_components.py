"""Exercise the interactive installer in a PTY without touching host services."""
import os
from pathlib import Path
import pty
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]


class Components(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / "patches").mkdir()
        (self.root / "patches/antizapret-awg-integration.sh").touch()
        (self.root / "vless").mkdir()
        (self.root / "vless/manage.py").touch()
        (self.root / "vless/setup_vless.py").write_text(
            "import os, sys\nwith open(os.environ['TRACE'], 'a') as f: print(sys.argv[1], file=f)\n"
            "sys.exit(int(os.getenv('VLESS_RC', '0')))\n"
        )
        src = (ROOT / "install.sh").read_text()
        # Keep the argument parser, menu, terminal reads and VLESS dispatch.
        # Redirect all host paths and replace the privileged installation steps.
        src = src.replace('$(id -u)', '0')
        for prefix in ('/etc/', '/opt/', '/usr/local/', '/root/'):
            src = src.replace(prefix, str(self.root) + prefix)
        src = src.removesuffix("\nmain\n")
        self.assertTrue(src.rstrip().endswith('}'))
        src = src.replace("collect_choices() {", "real_choices() {")
        (self.root / "install.sh").write_text(src + """
base_installed() { return 0; }
layer_installed() { test -e "$REPO_DIR/awg"; }
ask_port() { PORT_ANSWER=auto; }
collect_choices() {
    echo "choose $CLI_AWG_VER" >>"$TRACE"
    if [ "${REAL_CHOICES:-0}" = 1 ]; then real_choices "$@"; fi
}
awg_layer() { echo awg >>"$TRACE"; return "${AWG_RC:-0}"; }
menu_existing() { echo existing >>"$TRACE"; exit 0; }
update_layer() { echo update >>"$TRACE"; }
plan_entry() { echo plan >>"$TRACE"; }
main
""")

    def launch(self, answers, *args, rc=0, **env):
        trace = self.root / "trace"
        trace.write_text("")
        master, slave = pty.openpty()
        try:
            if answers is not None:
                os.write(master, answers.encode())
            run = subprocess.run(
                ["bash", "install.sh", *args], cwd=self.root, start_new_session=True,
                stdin=slave if answers is not None else subprocess.DEVNULL,
                env=dict(os.environ, TRACE=str(trace), AWG_REPO_BRANCH="alpha", **env),
                capture_output=True, text=True, timeout=6,
            )
        finally:
            os.close(slave)
            os.close(master)
        self.assertEqual(run.returncode, rc, run.stdout + run.stderr)
        return trace.read_text().splitlines()

    def test_all_combinations(self):
        for number, version in enumerate(("2", "3", "both"), 1):
            with self.subTest(version=version):
                awg = ["choose " + version, "awg"]
                self.assertEqual(self.launch(f"{number}\nнет\n"), awg)
                self.assertEqual(self.launch(f"{number}\nда\n"), awg + ["install"])
        self.assertEqual(self.launch("4\n"), ["install"])

    def test_defaults_cancel_and_invalid_choice(self):
        self.assertEqual(self.launch("\n\n"), ["choose both", "awg"])
        self.assertEqual(self.launch("9\n0\n"), [])

    def test_only_31_collects_its_own_preset(self):
        # Select 3.1 + VLESS, high preset, Web, Firefox, MTU 1280, default domain, no bot.
        self.assertEqual(self.launch("2\ny\n4\n3\n2\n3\n1\nn\n", REAL_CHOICES="1"),
                         ["choose 3", "awg", "install"])
        state = (self.root / "opt/antizapret-awg/install-state.env").read_text()
        for field in ("AWG_VER='3'", "AWG_PRESET3='high'", "AWG_TEMPLATE='web'",
                      "AWG_FP='firefox'", "AWG_MTU='1280'", "AWG_BOT_INSTALL='0'"):
            self.assertIn(field, state)
        self.assertNotIn("VLESS", state)

    def test_failures_do_not_start_or_repeat_other_component(self):
        self.assertEqual(self.launch("2\ny\n", AWG_RC="7", rc=7), ["choose 3", "awg"])
        self.assertEqual(self.launch("1\ny\n", VLESS_RC="8", rc=8),
                         ["choose 2", "awg", "install"])

    def test_installed(self):
        ctl = self.root / "usr/local/bin/az-vless"
        ctl.parent.mkdir(parents=True)
        ctl.touch(mode=0o755)
        self.assertEqual(self.launch("\n"), ["settings"])
        self.assertEqual(self.launch("2\n"), ["choose 3", "awg"])
        (self.root / "awg").touch()
        self.assertEqual(self.launch(""), ["existing"])

    def test_unattended_and_explicit_commands(self):
        self.assertEqual(self.launch(None), ["choose ", "awg"])
        self.assertEqual(self.launch("", "--awg", "3.1"), ["choose 3", "awg"])
        self.assertEqual(self.launch("", "--plan"), ["plan"])
        self.assertEqual(self.launch("", "--update"), ["update"])
        self.assertEqual(self.launch("", "--vless"), ["install"])


if __name__ == "__main__":
    unittest.main()
