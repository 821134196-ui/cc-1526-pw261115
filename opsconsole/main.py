#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""opsctl 可执行入口：python3 /path/to/opsconsole/main.py ..."""
from __future__ import annotations

import sys
from pathlib import Path

# 允许以脚本路径直接运行（此时 sys.path[0] 是包目录而非仓库根）。
_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from opsconsole.cli import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
