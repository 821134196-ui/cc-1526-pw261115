# -*- coding: utf-8 -*-
"""领域异常：携带退出码与可渲染的结构化报告。"""
from __future__ import annotations


class OpsError(Exception):
    def __init__(self, code: int, message: str, report: dict | None = None, *, level: str = "error"):
        super().__init__(message)
        self.code = code
        self.message = message
        self.report = report or {}
        self.level = level  # "error" | "warn"
