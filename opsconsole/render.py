# -*- coding: utf-8 -*-
"""终端渲染：命令回显、状态行、表格与结构化报告。"""
from __future__ import annotations

import os
import sys
from typing import IO, Any

from .errors import OpsError


class Reporter:
    def __init__(self, stream: IO[str] | None = None, color: bool | None = None):
        self.stream = stream or sys.stdout
        if color is None:
            color = bool(getattr(self.stream, "isatty", lambda: False)()) and os.environ.get("NO_COLOR") is None
        self.color = color

    def _paint(self, text: str, ansi: str) -> str:
        return f"{ansi}{text}\033[0m" if self.color else text

    def emit(self, text: str = "") -> None:
        self.stream.write(str(text) + "\n")
        self.stream.flush()

    def raw(self, text: str) -> None:
        self.stream.write(text)
        self.stream.flush()

    # ---- 语义化输出 ----
    def title(self, text: str) -> None:
        self.emit(self._paint(text, "\033[1;36m"))

    def section(self, text: str) -> None:
        self.emit()
        self.emit(self._paint("── " + text + " " + "─" * max(0, 72 - len(text)), "\033[1;37m"))

    def cmd(self, shell: str) -> None:
        self.emit(self._paint(f"  ▸ $ {shell}", "\033[36m"))

    def ok(self, text: str) -> None:
        self.emit(self._paint(f"  ✓ {text}", "\033[32m"))

    def warn(self, text: str) -> None:
        self.emit(self._paint(f"  ⚠ {text}", "\033[33m"))

    def error(self, text: str) -> None:
        self.emit(self._paint(f"  ✗ {text}", "\033[31m"))

    def info(self, text: str) -> None:
        self.emit(f"    {text}")

    def kv(self, key: str, value: Any, *, width: int = 22) -> None:
        self.emit(f"  {key:<{width}} {value}")

    def table(self, headers: list[str], rows: list[list[Any]], *, max_cell: int = 60) -> None:
        str_rows = [[("" if c is None else str(c)) for c in row] for row in rows]
        widths = [len(h) for h in headers]
        for row in str_rows:
            for i, cell in enumerate(row):
                widths[i] = max(widths[i], min(len(cell), max_cell))
        head = "  " + "  ".join(h.ljust(widths[i]) for i, h in enumerate(headers))
        self.emit(self._paint(head, "\033[1;37m"))
        self.emit("  " + "  ".join("-" * widths[i] for i in range(len(headers))))
        for row in str_rows:
            cells = []
            for i, cell in enumerate(row):
                if len(cell) > max_cell:
                    cell = cell[: max_cell - 3] + "..."
                cells.append(cell.ljust(widths[i]))
            self.emit("  " + "  ".join(cells))

    def json_block(self, obj: Any) -> None:
        import json
        self.emit(json.dumps(obj, ensure_ascii=False, indent=2, sort_keys=False))

    def ops_error(self, exc: OpsError) -> None:
        if exc.level == "warn":
            self.warn(f"[{exc.code}] {exc.message}")
        else:
            self.error(f"[{exc.code}] {exc.message}")
        report = exc.report or {}
        if report:
            self._render_report(report)

    def _render_report(self, report: dict) -> None:
        kind = report.get("kind")
        if kind == "conflict":
            self.section("基于已生效状态的冲突报告")
            for c in report.get("conflicts", []):
                self.emit(f"    · [{c.get('type')}] 键 {c.get('key')}")
                if "planned_base" in c:
                    self.kv("计划基线值", c["planned_base"])
                    self.kv("当前生效值", c["current_effective"])
                    self.kv("计划目标值", c["planned_to"])
                    self.kv("当前配置来源", c.get("effective_source"))
                    if c.get("archive_id"):
                        self.kv("归档保护", f"{c['archive_id']}（紧急单 {c.get('emergency_cr')}）")
                if "snapshot_value" in c:
                    self.kv("快照内旧值", c["snapshot_value"])
                    self.kv("归档保留值", c.get("archived_value"))
                    self.kv("会执行的命令(已阻止)", c.get("would_run"))
            if report.get("would_run") and not any(c.get("would_run") for c in report.get("conflicts", [])):
                self.kv("被阻止的命令", report["would_run"])
            self.emit(f"    报告已归档: {report.get('report_path', '')}")
        elif kind == "emergency_denied":
            self.section("紧急变更门禁")
            for k, v in report.items():
                if k in ("kind",):
                    continue
                self.kv(k, v)
        else:
            self.json_block(report)
