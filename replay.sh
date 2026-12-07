#!/usr/bin/env bash
# 一键重放：审批延迟 → 执行回执丢失 → 紧急窗口结束
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
exec python3 "$ROOT/opsconsole/main.py" replay --dir "$ROOT/run/replay" "$@"
