# -*- coding: utf-8 -*-
"""可注入时钟：交互式使用真实时钟；重放使用持久化的虚拟时钟以确定性地推进窗口。"""
from __future__ import annotations

import json
import time
from datetime import datetime, timezone, timedelta
from pathlib import Path

CST = timezone(timedelta(hours=8))


class RealClock:
    mode = "real"

    def epoch(self) -> int:
        return int(time.time())

    def iso(self) -> str:
        return datetime.now(CST).isoformat(timespec="seconds")


class VirtualClock:
    mode = "virtual"

    def __init__(self, path: Path, epoch_seconds: int):
        self.path = Path(path)
        self._epoch = int(epoch_seconds)

    @classmethod
    def init_at(cls, path: Path, iso_text: str) -> "VirtualClock":
        dt = datetime.fromisoformat(iso_text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=CST)
        clock = cls(path, int(dt.timestamp()))
        clock.persist()
        return clock

    @classmethod
    def load_or_init(cls, path: Path) -> "VirtualClock":
        path = Path(path)
        if path.exists():
            data = json.loads(path.read_text(encoding="utf-8"))
            return cls(path, int(data["now_epoch"]))
        clock = cls(path, int(time.time()))
        clock.persist()
        return clock

    def epoch(self) -> int:
        return self._epoch

    def iso(self) -> str:
        return datetime.fromtimestamp(self._epoch, tz=CST).isoformat(timespec="seconds")

    def persist(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps({"mode": "virtual", "now_epoch": self._epoch,
                                   "now_iso": self.iso()}, ensure_ascii=False, indent=2),
                       encoding="utf-8")
        tmp.replace(self.path)

    def advance(self, seconds: int) -> str:
        self._epoch += int(seconds)
        self.persist()
        return self.iso()

    def set_to(self, iso_text: str) -> str:
        dt = datetime.fromisoformat(iso_text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=CST)
        self._epoch = int(dt.timestamp())
        self.persist()
        return self.iso()


def parse_value(text: str):
    """把命令行 key=value 的值解析为 JSON 友好类型。"""
    if text == "true":
        return True
    if text == "false":
        return False
    if text in ("null", "None"):
        return None
    try:
        return int(text)
    except ValueError:
        pass
    try:
        return float(text)
    except ValueError:
        pass
    return text
