# -*- coding: utf-8 -*-
"""持久化层：每张变更单一个 JSON 文件，事件/命令为追加式 JSONL，归档为不可变记录。"""
from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any, Iterable


def atomic_write_json(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp-", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(obj, fh, ensure_ascii=False, indent=2, sort_keys=False)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


class Store:
    def __init__(self, workdir: Path | str):
        self.workdir = Path(workdir)
        self.state_dir = self.workdir / "state"
        self.changes_dir = self.state_dir / "changes"
        self.receipts_dir = self.state_dir / "receipts"
        self.archive_dir = self.state_dir / "archive"
        self.archive_snapshots_dir = self.archive_dir / "snapshots"
        self.conflicts_dir = self.state_dir / "conflicts"
        self.clock_path = self.state_dir / "clock.json"
        for d in (self.changes_dir, self.receipts_dir, self.archive_snapshots_dir,
                  self.conflicts_dir):
            d.mkdir(parents=True, exist_ok=True)
        self.events_path = self.state_dir / "events.jsonl"
        self.commands_path = self.state_dir / "commands.jsonl"
        self.archive_index_path = self.archive_dir / "index.json"
        if not self.archive_index_path.exists():
            atomic_write_json(self.archive_index_path, {"archives": []})

    # ---------- 变更单 ----------
    def change_path(self, cid: str) -> Path:
        safe = "".join(ch if ch.isalnum() or ch in ".-_" else "-" for ch in cid)
        return self.changes_dir / f"{safe}.json"

    def save_change(self, cr: dict) -> Path:
        path = self.change_path(cr["id"])
        atomic_write_json(path, cr)
        return path

    def load_change(self, cid: str) -> dict:
        path = self.change_path(cid)
        if not path.exists():
            raise KeyError(cid)
        return json.loads(path.read_text(encoding="utf-8"))

    def list_changes(self) -> list[dict]:
        items = []
        for path in sorted(self.changes_dir.glob("*.json")):
            try:
                items.append(json.loads(path.read_text(encoding="utf-8")))
            except json.JSONDecodeError:
                continue
        # 建单时间顺序（ISO 字符串可字典序比较），同时间按 id
        items.sort(key=lambda c: (c.get("created_at_iso", ""), c.get("id", "")))
        return items

    def list_rollbacks(self, cr_id: str | None = None) -> list[dict]:
        out = [c for c in self.list_changes() if c.get("kind") == "rollback"]
        if cr_id:
            out = [c for c in out if c.get("rollback_of") == cr_id]
        return out

    def next_rollback_id(self, cr_id: str) -> str:
        return f"RB-{cr_id}-{len(self.list_rollbacks(cr_id)) + 1}"

    # ---------- JSONL 日志 ----------
    def append_jsonl(self, path: Path, record: dict) -> dict:
        record = dict(record)
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        return record

    def read_jsonl(self, path: Path) -> list[dict]:
        if not path.exists():
            return []
        out = []
        for line in path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line:
                out.append(json.loads(line))
        return out

    def event(self, clock, etype: str, *, cr_id: str | None = None, actor: str = "",
             detail: dict | None = None) -> dict:
        seq = len(self.read_jsonl(self.events_path)) + 1
        rec = {"seq": seq, "ts": clock.iso(), "epoch": clock.epoch(),
               "type": etype, "cr_id": cr_id, "actor": actor, "detail": detail or {}}
        return self.append_jsonl(self.events_path, rec)

    def events(self, cr_id: str | None = None) -> list[dict]:
        evs = self.read_jsonl(self.events_path)
        if cr_id:
            evs = [e for e in evs if e.get("cr_id") == cr_id]
        return evs

    def commands(self) -> list[dict]:
        return self.read_jsonl(self.commands_path)

    # ---------- 回执 ----------
    def write_receipt(self, name: str, receipt: dict) -> Path:
        path = self.receipts_dir / name
        atomic_write_json(path, receipt)
        return path

    # ---------- 冲突报告 ----------
    def save_conflict_report(self, name: str, report: dict) -> Path:
        path = self.conflicts_dir / f"{name}.json"
        atomic_write_json(path, report)
        return path

    def list_conflict_reports(self) -> list[dict]:
        out = []
        for path in sorted(self.conflicts_dir.glob("*.json")):
            out.append(json.loads(path.read_text(encoding="utf-8")))
        return out

    # ---------- 归档 ----------
    def save_archive(self, record: dict) -> Path:
        arc_id = record["archive_id"]
        path = self.archive_dir / f"{arc_id}.json"
        atomic_write_json(path, record)
        index = json.loads(self.archive_index_path.read_text(encoding="utf-8"))
        index["archives"] = [a for a in index.get("archives", []) if a.get("archive_id") != arc_id]
        index["archives"].append({
            "archive_id": arc_id,
            "source_cr": record.get("source_cr"),
            "kind": record.get("kind"),
            "service": record.get("service"),
            "protected_keys": record.get("protected_keys", []),
            "archived_at": record.get("archived_at"),
            "path": str(path),
        })
        atomic_write_json(self.archive_index_path, index)
        return path

    def list_archives(self) -> list[dict]:
        if not self.archive_index_path.exists():
            return []
        return json.loads(self.archive_index_path.read_text(encoding="utf-8")).get("archives", [])

    def load_archive(self, arc_id: str) -> dict:
        return json.loads((self.archive_dir / f"{arc_id}.json").read_text(encoding="utf-8"))

    def all_archive_records(self) -> list[dict]:
        records = []
        for entry in self.list_archives():
            records.append(json.loads(Path(entry["path"]).read_text(encoding="utf-8")))
        return records

    # ---------- 通用 ----------
    def write_json(self, rel: str, obj: Any) -> Path:
        path = self.state_dir / rel
        atomic_write_json(path, obj)
        return path

    def read_json(self, rel: str, default: Any = None) -> Any:
        path = self.state_dir / rel
        if not path.exists():
            return default
        return json.loads(path.read_text(encoding="utf-8"))


def shell_join(argv: Iterable[str]) -> str:
    import shlex
    return " ".join(shlex.quote(a) for a in argv)
