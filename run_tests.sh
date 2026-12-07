#!/usr/bin/env bash
# 运行全部单元/集成测试（仅依赖 Python 标准库 + unittest）
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$ROOT"
exec python3 -m unittest discover -s tests -t "$ROOT" -v "$@"
