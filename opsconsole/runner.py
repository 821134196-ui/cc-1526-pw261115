# -*- coding: utf-8 -*-
"""命令执行器：所有对真实 test-svc 的操作都经此派发。

- 每条命令都在 state/commands.jsonl 留痕（argv、shell 形式、时间、退出码）；
- 执行前在终端回显实际命令；
- 支持故障注入 lose-receipt：命令真实执行（副作用发生），但工作流层收到
  “回执丢失”的未知结果，必须转而以已生效状态对账。
"""
from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .store import Store, shell_join


@dataclass
class CommandResult:
    argv: list[str]
    shell: str
    rc: int | None
    stdout: str = ""
    stderr: str = ""
    receipt_lost: bool = False
    raw_rc: int | None = None
    cmd_id: str = ""
    timed_out: bool = False

    @property
    def ok(self) -> bool:
        return (not self.receipt_lost) and self.rc == 0


class CommandRunner:
    def __init__(self, store: Store, reporter, clock, timeout: int = 120):
        self.store = store
        self.reporter = reporter
        self.clock = clock
        self.timeout = timeout
        self._seq = self._count_command_records()
        self.last_cmd_id = ""

    def _count_command_records(self) -> int:
        return len(self.store.read_jsonl(self.store.commands_path))

    def run(self, argv: list[str], *, fault: str | None = None,
            purpose: str = "") -> CommandResult:
        self._seq += 1
        cmd_id = f"CMD-{self._seq:04d}"
        self.last_cmd_id = cmd_id
        shell = shell_join(argv)
        started = self.clock.iso()
        self.store.append_jsonl(self.store.commands_path, {
            "cmd_id": cmd_id, "phase": "dispatched", "ts": started,
            "epoch": self.clock.epoch(), "purpose": purpose,
            "argv": argv, "shell": shell, "fault": fault,
        })
        self.reporter.cmd(shell)

        try:
            env = dict(os.environ)
            env["TESTSVC_CLOCK_NOW"] = self.clock.iso()
            proc = subprocess.run(
                argv, capture_output=True, text=True, timeout=self.timeout,
                cwd=str(Path(argv[0]).parent) if Path(argv[0]).is_absolute() else None,
                env=env,
            )
            rc, out, err = proc.returncode, proc.stdout, proc.stderr
            timed_out = False
        except subprocess.TimeoutExpired as exc:
            rc, out, err = -1, exc.stdout or "", exc.stderr or ""
            if isinstance(out, bytes):
                out = out.decode("utf-8", "replace")
            if isinstance(err, bytes):
                err = err.decode("utf-8", "replace")
            timed_out = True

        if fault == "lose-receipt":
            # 命令已在真实服务上执行（rc 已产生），但执行回执在回传链路丢失。
            self.store.append_jsonl(self.store.commands_path, {
                "cmd_id": cmd_id, "phase": "receipt_lost", "ts": self.clock.iso(),
                "purpose": purpose, "raw_rc": rc,
                "stdout_len": len(out or ""), "stderr_tail": (err or "")[-500:],
                "note": "命令已派发并执行，但回执未送达工作流；需 verify 以生效状态对账",
            })
            self.reporter.warn("执行回执丢失：命令已发出，确认回执未返回（副作用可能已生效）")
            return CommandResult(argv=argv, shell=shell, rc=None, stdout=out or "",
                                stderr=err or "", receipt_lost=True, raw_rc=rc,
                                cmd_id=cmd_id, timed_out=timed_out)

        self.store.append_jsonl(self.store.commands_path, {
            "cmd_id": cmd_id, "phase": "done", "ts": self.clock.iso(),
            "purpose": purpose, "rc": rc,
            "stdout": (out or "")[-4000:], "stderr_tail": (err or "")[-1000:],
            "timed_out": timed_out,
        })
        if rc != 0 and err:
            self.reporter.emit(f"    stderr: {err.strip()[:500]}")
        return CommandResult(argv=argv, shell=shell, rc=rc, stdout=out or "",
                            stderr=err or "", cmd_id=cmd_id, timed_out=timed_out)
