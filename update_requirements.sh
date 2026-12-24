#!/usr/bin/env bash
# 由 requirements*.in 重新產生鎖定版本的 requirements*.txt。需要 uv（pip install uv）。
#   ./update_requirements.sh             只套用 .in 的修改，其他套件維持目前版本
#   ./update_requirements.sh --upgrade   間接套件一併升到最新
set -euo pipefail
cd "$(dirname "$0")"
for name in requirements requirements-dev; do
    uv pip compile -q "$@" --python-version 3.11 --python-platform x86_64-unknown-linux-gnu \
        --custom-compile-command ./update_requirements.sh "$name.in" -o "$name.txt"
done
