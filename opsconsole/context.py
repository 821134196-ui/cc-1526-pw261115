# -*- coding: utf-8 -*-
"""运行上下文：把工作目录、时钟、存储、命令执行器、服务客户端与渲染器装配起来。"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from .clock import RealClock, VirtualClock
from .render import Reporter
from .runner import CommandRunner
from .service import TestSvcClient
from .store import Store

REPO_ROOT = Path(__file__).resolve().parent.parent
TESTSVC_SCRIPT = REPO_ROOT / "bin" / "testsvc"
DEFAULT_WORKDIR = REPO_ROOT / ".ops-work"
REPLAY_WORKDIR = REPO_ROOT / "run" / "replay"


@dataclass
class Context:
    workdir: Path
    clock: object
    store: Store
    runner: CommandRunner
    svc: TestSvcClient
    out: Reporter

    @classmethod
    def build(cls, workdir: str | Path | None = None, *, virtual: bool = False,
              out: Reporter | None = None) -> "Context":
        wd = Path(workdir or DEFAULT_WORKDIR)
        store = Store(wd)
        if virtual:
            clock = VirtualClock.load_or_init(store.clock_path)
        else:
            clock = RealClock()
        reporter = out or Reporter()
        runner = CommandRunner(store, reporter, clock)
        svc = TestSvcClient(TESTSVC_SCRIPT, wd / "lab" / "test-svc", runner)
        return cls(workdir=wd, clock=clock, store=store, runner=runner, svc=svc, out=reporter)
