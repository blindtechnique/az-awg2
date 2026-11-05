#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Форма setup_udp_tunnel_sock определяется по ЗАГОЛОВКАМ, а не по номеру версии.

ЗАЧЕМ. В апстримном src/compat/compat.h стоит

    #if LINUX_VERSION_CODE < KERNEL_VERSION(7, 1, 5)
    #define setup_udp_tunnel_sock(net, sk, sock_cfg) \\
            setup_udp_tunnel_sock(net, sk->sk_socket, sock_cfg)
    #define udp_tunnel_sock_release(sk) udp_tunnel_sock_release(sk->sk_socket)
    #endif

то есть выбор формы по НОМЕРУ версии ядра. Ubuntu внесла новую сигнатуру
(struct socket * -> struct sock *) в 7.0.0-38 и в HWE-ядро 24.04, номер версии
не тронув. Макрос срабатывает, подставляет sk->sk_socket там, где ядро ждёт
sock, и сборка падает на «incompatible pointer type». Это upstream issue #259.

Ровно это положило боевой сервер: модуль не пересобрался после обновления
ядра, оба юнита слоя 2.0 ушли в failed, 62 клиента остались без связи.

ПОЧЕМУ НЕ ВЕРСИЯ И НЕ ABI. Проверка по номеру версии или по
UTS_UBUNTU_RELEASE_ABI обязана знать про каждое такое ядро заранее, а бэкпорты
приходят без предупреждения: в #259 этот подход сломал postinst на 7.0.0-14.
Проверка по заголовкам знает ровно то, что лежит на машине.

ПОЧЕМУ ОТВЕТ НЕ ВПИСЫВАЕТСЯ ЗДЕСЬ. DKMS пересобирает модуль при каждом новом
ядре ИЗ ЭТИХ ЖЕ исходников. Ответ, вшитый сейчас, после обновления ядра стал
бы неверным — то есть мы воспроизвели бы ту самую беду, от которой переезд на
DKMS и делался. Поэтому сюда вписывается не ответ, а СПОСОБ его получить:
Kbuild смотрит заголовки на каждой сборке.

ПОЧЕМУ Kbuild, А НЕ Makefile. src/Makefile — внешняя обёртка, она лишь зовёт
make -C у ядра. Переменные ccflags-y читает src/Kbuild, и он исполняется при
каждой сборке модуля. Дописанное в Makefile не дошло бы до компилятора вовсе —
молча, без единой жалобы.

ОТНОШЕНИЕ К АПСТРИМУ. PR #218 чинит то же самое через
__builtin_types_compatible_p и открыт с 17.08.2026 без мержа. Мы не берём его
диф: это чужой невлитый код в ядро. Здесь — своя правка в три строки, которую
можно прочитать целиком.

Скрипт идемпотентен: повторный запуск ничего не меняет. Ненайденный якорь —
громкий отказ, а не тихий пропуск: молча не пропатченный модуль собрался бы
сегодня и лёг на следующем обновлении ядра.

    kmod-udp-tunnel-sig.py <каталог src модуля>
"""

import os
import re
import sys

MARK = "AWG_UDP_TUNNEL_TAKES_SOCK"

# В $(shell …) НЕЛЬЗЯ использовать case: его «)» ломают подсчёт скобок у make,
# и присваивание разъезжается непредсказуемо. Поэтому if/elif с grep.
# Диапазон sed кончается на «;», а не на «)», по той же причине.
# Различение надёжное: «struct socket *» не совпадает с «struct sock \*», потому
# что после sock идёт «et».
KBUILD_BLOCK = """
# ── awg: форма setup_udp_tunnel_sock определяется по заголовкам ядра ─────────
# Ubuntu внесла новую сигнатуру бэкпортом в 7.0.0-38 и в HWE-ядро 24.04, номер
# версии не тронув, поэтому апстримная проверка по LINUX_VERSION_CODE в
# compat/compat.h выбирает неверную форму и сборка падает на «incompatible
# pointer type» (upstream issue #259). Решение принимается ЗДЕСЬ, на каждой
# сборке: тогда оно верно и после обновления ядра, когда DKMS пересоберёт
# модуль из этих же исходников.
#   1 — ядро берёт struct sock *, подстановка sk->sk_socket ВРЕДНА;
#   2 — ядро берёт struct socket *, подстановка нужна;
#   0 — определить не удалось, остаётся апстримное сравнение по версии.
AWG_UDP_TUNNEL_H := $(firstword $(wildcard $(srctree)/include/net/udp_tunnel.h \
/lib/modules/$(KERNELRELEASE)/build/include/net/udp_tunnel.h))
AWG_UDP_TUNNEL_TAKES_SOCK := $(shell if [ ! -r '$(AWG_UDP_TUNNEL_H)' ]; then \
echo 0; elif sed -n '/void[[:space:]][[:space:]]*setup_udp_tunnel_sock/,/;/p' \
'$(AWG_UDP_TUNNEL_H)' | tr -d '\\n' | grep -q 'struct sock \\*'; then echo 1; \
elif sed -n '/void[[:space:]][[:space:]]*setup_udp_tunnel_sock/,/;/p' \
'$(AWG_UDP_TUNNEL_H)' | tr -d '\\n' | grep -q 'struct socket \\*'; then echo 2; \
else echo 0; fi)
ccflags-y += -DAWG_UDP_TUNNEL_TAKES_SOCK=$(AWG_UDP_TUNNEL_TAKES_SOCK)
"""

GUARD_RE = re.compile(
    r"^#if\s+LINUX_VERSION_CODE\s*<\s*KERNEL_VERSION\(\s*(\d+)\s*,\s*(\d+)\s*,\s*(\d+)\s*\)\s*$"
)


def die(msg):
    sys.stderr.write("kmod-udp-tunnel-sig: %s\n" % msg)
    raise SystemExit(1)


def new_guard(a, b, c):
    """Апстримные номера версии СОХРАНЯЕМ: если апстрим их поправит, наш патч
    не должен подменять их своими — иначе на ядрах между старым и новым
    порогом мы выберем форму вместо апстрима и молча разойдёмся с ним."""
    return (
        "/* awg: форму выбирает сборка по заголовкам ядра — см. блок\n"
        " * %s в Kbuild. Апстримное сравнение по номеру\n"
        " * версии оставлено запасным путём: Ubuntu внесла новую сигнатуру\n"
        " * бэкпортом, не тронув номер (upstream issue #259), поэтому одному\n"
        " * номеру доверять нельзя, но и терять его незачем.\n"
        " *   1 — ядро берёт struct sock *, подстановка ниже ВРЕДНА;\n"
        " *   2 — ядро берёт struct socket *, подстановка нужна;\n"
        " *   0 или не определено — решает номер версии, как у апстрима.\n"
        " */\n"
        "#if (%s == 2) || \\\n"
        "    (%s == 0 && LINUX_VERSION_CODE < KERNEL_VERSION(%s, %s, %s))"
        % (MARK, MARK, MARK, a, b, c)
    )


def block_body(lines, i):
    """Тело условного блока, начатого на строке i: до первой же другой
    директивы ветвления.

    Считать «окном в N строк» нельзя, и это выяснилось на стенде: в compat.h
    условные блоки стоят вплотную, и окно от ПРЕДЫДУЩЕГО #if дотягивалось до
    нашей подстановки. Получалось два якоря вместо одного, то есть отказ на
    совершенно нормальном файле. Границу блока надо уважать."""
    out = []
    for line in lines[i + 1 :]:
        s = line.strip()
        if s.startswith(("#endif", "#if", "#else", "#elif")):
            break
        out.append(line)
    return "\n".join(out)


def patch_compat(path):
    with open(path, encoding="utf-8") as f:
        text = f.read()
    if MARK in text:
        return "уже пропатчен"

    lines = text.split("\n")
    hits = []
    for i, line in enumerate(lines):
        m = GUARD_RE.match(line.strip())
        if not m:
            continue
        # Якорь — не просто «#if по версии», а именно тот, в ТЕЛЕ которого
        # стоит подстановка setup_udp_tunnel_sock. Таких #if в файле десятки, и
        # попасть не в тот означает сломать совместимость в другом месте.
        if "#define setup_udp_tunnel_sock" in block_body(lines, i):
            hits.append((i, m))

    if not hits:
        die(
            "в %s не найден якорь: «#if LINUX_VERSION_CODE < KERNEL_VERSION(...)», "
            "за которым идёт «#define setup_udp_tunnel_sock».\n"
            "Апстрим изменил этот блок — патч применять НЕЛЬЗЯ, пока он не "
            "переписан под новый вид. Без него модуль не соберётся на ядрах с "
            "бэкпортом сигнатуры (upstream #259)." % path
        )
    if len(hits) > 1:
        die(
            "в %s таких якорей %d, а должен быть один. Не угадываю — "
            "разберись руками." % (path, len(hits))
        )

    i, m = hits[0]
    lines[i] = new_guard(m.group(1), m.group(2), m.group(3))
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write("\n".join(lines))
    return "якорь на строке %d заменён" % (i + 1)


def patch_kbuild(path):
    with open(path, encoding="utf-8") as f:
        text = f.read()
    if MARK in text:
        return "уже пропатчен"
    if "ccflags-y" not in text:
        die(
            "в %s нет ни одной строки ccflags-y — это не тот файл, который "
            "читает kbuild, и дописанное в него до компилятора не дойдёт." % path
        )
    if not text.endswith("\n"):
        text += "\n"
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(text + KBUILD_BLOCK)
    return "блок определения дописан"


def main():
    if len(sys.argv) != 2:
        die("нужен один аргумент: каталог src модуля")
    src = sys.argv[1]
    compat = os.path.join(src, "compat", "compat.h")
    kbuild = os.path.join(src, "Kbuild")
    for p in (compat, kbuild):
        if not os.path.isfile(p):
            die("нет файла %s — каталог «%s» не похож на src модуля" % (p, src))

    print("kmod-udp-tunnel-sig: compat.h — %s" % patch_compat(compat))
    print("kmod-udp-tunnel-sig: Kbuild   — %s" % patch_kbuild(kbuild))

    # Проверяем РЕЗУЛЬТАТ, а не факт записи. Патч, который «применился», но не
    # оставил следа, — это молча несобирающийся модуль через месяц.
    for p in (compat, kbuild):
        with open(p, encoding="utf-8") as f:
            if MARK not in f.read():
                die("после правки в %s нет метки %s — патч не применился" % (p, MARK))
    print("kmod-udp-tunnel-sig: метка %s на месте в обоих файлах" % MARK)


if __name__ == "__main__":
    main()
