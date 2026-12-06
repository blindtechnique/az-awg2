"""Render the stable release README from the candidate without changing the checkout."""
from pathlib import Path
import re
import sys

source = (Path(__file__).resolve().parents[1] / "README.md").read_text(encoding="utf8")
warning = r"(?m)^> \[!IMPORTANT\]\n> Это ветка разработки \*\*(?:alpha|beta)\*\*\..*$"
source = re.sub(warning, "> Перед обновлением действующего сервера сохраните резервную копию вне VPS.", source)
source = re.sub(r"(?m)^git clone --branch (?:alpha|beta|main) --single-branch ",
                "git clone --branch main --single-branch ", source)
if "git clone --branch main --single-branch " not in source or "Это ветка разработки" in source:
    raise SystemExit("Check release channel commands and warning")
if re.search(r"(?m)^(?:git clone --branch |AWG_REPO_BRANCH=|az-awg2-update )(?:alpha|beta)\b", source):
    raise SystemExit("Development channel remains in release commands")
sys.stdout.buffer.write(source.encode("utf8"))
