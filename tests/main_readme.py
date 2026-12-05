"""Render the release README to stdout. Never edit the beta checkout."""
from pathlib import Path
import re
import sys

source = (Path(__file__).resolve().parents[1] / "README.md").read_text(encoding="utf8")
source = re.sub(r"(?m)^(?:\*\*Локальная alpha\*\*|> В этой локальной ветке VLESS).*\n\n", "", source)
warning = re.search(r"(?m)^> \*\*(?:Это ветка|Базовая ветка AWG —) `beta`\.", source)
if warning:
    start = warning.start()
    source = source[:start] + source[source.index("## Сохранение клиентов", start):]
    start = source.index("## Ветки `main` и `beta`")
    source = source[:start] + source[source.index("## Диагностика", start):]
source = source.replace("Что нового в ветке beta", "Изменения выпуска")
body, heading, history = source.partition("## История изменений")
source = re.sub(r"(?<![-\w])beta(?![.\w-])", "main", body) + heading + history
if "/main/update.sh | bash -s main" not in source or "AWG_REPO_BRANCH=main" not in source:
    raise SystemExit("Check release channel commands")
sys.stdout.buffer.write(source.encode("utf8"))
