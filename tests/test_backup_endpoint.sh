#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-or-later
# Keep the 2.1 CI entry point. Archive logic now lives in awg_archive.py.
set -eu
cd "$(dirname "$0")/.."
bash tests/test_endpoint.sh
python3 tests/restore_cases.py
