# -*- coding: utf-8 -*-
"""testsvc 客户端：把领域操作翻译成 bin/testsvc 的真实命令行。"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .errors import OpsError
from .constants import EXIT_FAILED


class TestSvcClient:
    def __init__(self, script_path: Path, root: Path, runner):
        self.script_path = Path(script_path)
        self.root = Path(root)
        self.runner = runner

    def _base(self, *extra: str) -> list[str]:
        return ["python3", str(self.script_path), "--root", str(self.root), *extra]

    def _json(self, result, purpose: str) -> dict[str, Any]:
        if result.receipt_lost:
            raise OpsError(EXIT_FAILED, f"{purpose} 的回执丢失，不能解析结果",
                           {"cmd_id": result.cmd_id})
        if result.rc != 0:
            raise OpsError(EXIT_FAILED, f"{purpose} 执行失败（rc={result.rc}）: {result.stderr.strip()[:400]}")
        try:
            return json.loads(result.stdout)
        except json.JSONDecodeError as exc:
            raise OpsError(EXIT_FAILED, f"{purpose} 输出不是 JSON: {exc}; stdout={result.stdout[:300]}")

    def init(self) -> dict:
        res = self.runner.run(self._base("init"), purpose="初始化测试服务")
        return self._json(res, "testsvc init")

    def show(self) -> dict:
        res = self.runner.run(self._base("show"), purpose="读取已生效配置")
        return self._json(res, "testsvc show")

    def patch(self, patch: dict, source: str, note: str = "", *, fault: str | None = None) -> dict:
        argv = self._base("patch", "--patch", json.dumps(patch, ensure_ascii=False, sort_keys=True),
                          "--source", source)
        if note:
            argv += ["--note", note]
        res = self.runner.run(argv, fault=fault, purpose=f"应用配置变更 {source}")
        if res.receipt_lost:
            # 向上传递“回执丢失”信号，由工作流把单据置为 RECEIPT_UNKNOWN
            return {"_receipt_lost": True, "_raw_rc": res.raw_rc, "_result": res}
        return self._json(res, f"testsvc patch {source}")

    def snapshot(self, tag: str) -> dict:
        res = self.runner.run(self._base("snapshot", "--tag", tag), purpose=f"配置快照 {tag}")
        return self._json(res, "testsvc snapshot")

    def restore(self, snapshot: str | Path, source: str, note: str = "") -> dict:
        argv = self._base("restore", "--snapshot", str(snapshot), "--source", source)
        if note:
            argv += ["--note", note]
        res = self.runner.run(argv, purpose=f"从快照恢复 {source}")
        return self._json(res, "testsvc restore")

    def effects(self, source: str | None = None) -> list[dict]:
        argv = self._base("effects")
        if source:
            argv += ["--source", source]
        res = self.runner.run(argv, purpose=f"读取效果台账 {source or 'ALL'}")
        if res.rc != 0:
            raise OpsError(EXIT_FAILED, f"testsvc effects 失败: {res.stderr.strip()[:300]}")
        records = []
        for line in res.stdout.splitlines():
            line = line.strip()
            if line:
                records.append(json.loads(line))
        return records

    def health(self) -> str:
        res = self.runner.run(self._base("health"), purpose="健康检查")
        return res.stdout.strip()

    @property
    def config_path(self) -> Path:
        return self.root / "config.json"
