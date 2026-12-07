# -*- coding: utf-8 -*-
"""确定性故障重放。

严格按题目要求的顺序编排三个故障节拍：
  ① 审批延迟（普通单 N1 停在第一段确认之后，等待第二段；期间紧急单 E1
     触碰同一 test-svc 的同一限流键，执行、验证、事后归档）
  ② 执行回执丢失（N1 修订后真实执行但回执丢失，verify 以已生效状态对账重建）
  ③ 紧急窗口结束（虚拟时钟越过 E1/E2 窗口；迟到的 E2 破窗执行被门禁拒绝）

随后演示核心安全属性：旧预案对 N1 做建单基线整份回滚 → 归档守卫发现会把
E1 的紧急修复 rate_limit_qps=400 改回 100 → 阻止且命令不执行；改用 scoped
键级回滚只复原 N1 自己的 timeout_ms。最终 provenance 给出每个键的配置来源。

每个步骤都以真实子进程运行 `opsctl`（即用户实际使用的终端工具），
其子进程回显的 `▸ $ .../bin/testsvc ...` 就是每步实际执行的命令。
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .context import REPO_ROOT
from .render import Reporter
from .store import Store, shell_join

MAIN_PY = REPO_ROOT / "opsconsole" / "main.py"

T0_ISO = "2026-12-08T09:00:00+08:00"


@dataclass
class Step:
    title: str
    argv: list[str]
    expect_rc: int = 0
    kind: str = "step"  # step | beat


# 场景脚本：顺序即叙事顺序
def scenario_steps() -> list[Step]:
    return [
        Step("准备：把虚拟时钟固定到演练起点", ["clock", "init", "--at", T0_ISO]),
        Step("初始化测试服务 test-svc（真实 config.json + 效果台账）", ["init"]),

        Step("创建普通变更 N1：timeout 1000→2500，同时计划把 rate_limit 100→150",
             ["new", "normal", "--id", "N1",
              "--title", "调整 test-svc 超时与限流基线",
              "--set", "timeout_ms=2500", "--set", "rate_limit_qps=150",
              "--by", "alice", "--reason", "日常容量 tuning，建单基线 v1"]),
        Step("普通变更 · 第一段确认（审批批准）",
             ["approve", "N1", "--by", "bob-approver",
              "--note", "变更单已评审，批准；第二段执行确认待值班操作人"]),

        Step("节拍① 审批延迟：第二段执行确认迟迟未到，时钟推进 150s",
             ["clock", "advance", "150"]),

        Step("故障发生：创建紧急变更 E1（限流过低导致 5xx），窗口 90s、范围仅限 rate_limit_qps",
             ["emergency", "create", "--id", "E1",
              "--title", "紧急热修：rate_limit_qps 过低引发 5xx 激增",
              "--set", "rate_limit_qps=400", "--ttl", "90",
              "--scope-keys", "rate_limit_qps",
              "--by", "oncall-dave", "--reason", "P1 告警：5xx 率 12%，需立即提限流"]),
        Step("紧急执行 E1（break-glass，窗口内、范围内）——实际命令落盘",
             ["emergency", "exec", "E1", "--break-glass", "--by", "oncall-dave"]),
        Step("验证 E1：以生效配置与效果台账确认热修生效", ["verify", "E1"]),
        Step("事后归档 E1：固化修复后配置、计算指纹，形成受保护基线 ARC-E1",
             ["archive", "E1", "--by", "audit-bot"]),

        Step("审批延迟结束：N1 的第二段执行确认延迟到达（此时生效状态已不是建单基线）",
             ["clock", "advance", "50"]),
        Step("普通变更 · 第二段确认（执行授权）",
             ["confirm", "N1", "--by", "carol-operator",
              "--note", "延迟的执行确认到达；尚未意识到 E1 已改同一键"]),
        Step("执行 N1：基于已生效状态冲突查找 → 发现 rate_limit 已被 E1 改为 400，阻止",
             ["exec", "N1"], expect_rc=3),

        Step("冲突处置：rebase N1，剔除被紧急修复占用的 rate_limit_qps，仅保留 timeout",
             ["rebase", "N1", "--drop-key", "rate_limit_qps",
              "--by", "carol-operator",
              "--note", "E1/ARC-E1 已将限流提至 400 且归档保护；N1 rev2 不再触碰该键"]),
        Step("修订后重新进行第一段确认（审批）",
             ["approve", "N1", "--by", "bob-approver", "--note", "rev2 移除限流键，重新审批"]),
        Step("修订后重新进行第二段确认（执行授权）",
             ["confirm", "N1", "--by", "carol-operator", "--note", "rev2 重新确认执行"]),

        Step("为同一事件准备第二个紧急变更 E2（副本上限 3→6），窗口 25s、范围 max_replicas",
             ["clock", "advance", "15"]),
        Step("创建 E2",
             ["emergency", "create", "--id", "E2",
              "--title", "紧急扩容预案：提高 max_replicas 上限",
              "--set", "max_replicas=6", "--ttl", "25",
              "--scope-keys", "max_replicas", "--by", "oncall-dave",
              "--reason", "连接数打满，预备扩容；执行人暂时被回执对账占用"]),

        Step("节拍② 执行回执丢失：执行 N1 rev2（命令真实执行），注入回执丢失",
             ["exec", "N1", "--fault", "lose-receipt"], expect_rc=7),
        Step("验证 N1：不盲目重跑，读取生效配置+效果台账对账，重建回执并确认",
             ["verify", "N1"]),

        Step("节拍③ 紧急窗口结束：时钟推进 30s（越过 E1 的 240s 与 E2 的 240s 截止）",
             ["clock", "advance", "30"]),
        Step("窗口结束后尝试迟到执行 E2 → 紧急门禁拒绝，命令不派发，E2 标记 EXPIRED",
             ["emergency", "exec", "E2", "--break-glass", "--by", "oncall-dave"], expect_rc=5),

        Step("回滚前仪表盘：查看当前生效配置与全部单据状态", ["status"]),
        Step("危险的普通回滚：按旧预案用 N1 建单基线快照整份恢复（会把 E1 的 400 改回 100）",
             ["rollback", "N1", "--mode", "baseline-snapshot",
              "--by", "carol-operator", "--reason", "沿用旧 runbook：恢复 N1 建单前整份配置"],
         expect_rc=6),
        Step("确认拦截后生效状态未变：rate_limit_qps 仍为 400（真实读取 config.json）",
             ["effective"]),
        Step("合规回滚：scoped 键级回滚 RB-N1-2，仅逆向 N1 实际生效的 timeout_ms 2500→1000",
             ["rollback", "N1", "--mode", "scoped",
              "--by", "carol-operator",
              "--reason", "按归档守卫报告缩小回滚面，保留 E1 紧急修复"]),

        Step("最终配置来源溯源：每个键的最终值、来源单号与效果台账证据", ["provenance"]),
        Step("冲突/拦截报告清单", ["conflicts"]),
        Step("实际执行命令台账（commands.jsonl 的终端视图）", ["commands", "--limit", "50"]),
    ]


def _run_opsctl(workdir: Path, argv: list[str]) -> tuple[int, str]:
    cmd = [sys.executable, str(MAIN_PY), "--workdir", str(workdir), "--virtual-clock", *argv]
    env = dict(os.environ)
    env["PYTHONUNBUFFERED"] = "1"
    proc = subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=180)
    output = proc.stdout
    if proc.stderr:
        output += ("\n[stderr]\n" + proc.stderr if proc.stderr.strip() else "")
    return proc.returncode, output


def _load_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def check_invariants(workdir: Path) -> dict[str, Any]:
    """直接读取落盘状态，校验场景必须成立的不变量。"""
    wd = Path(workdir)
    config = _load_json(wd / "lab" / "test-svc" / "config.json")
    keys = config["keys"]
    store = Store(wd)
    changes = {c["id"]: c for c in store.list_changes()}
    events = store.events()
    event_types = [e["type"] for e in events]
    dispatched = [r for r in store.commands() if r.get("phase") == "dispatched"]
    patch_cmds = [r for r in dispatched if " patch " in r.get("shell", "") and "--patch" in r.get("shell", "")]
    restore_cmds = [r for r in dispatched if " restore " in r.get("shell", "")]
    cp_cmds = [r for r in dispatched if r.get("shell", "").startswith("cp ")]
    sha_cmds = [r for r in dispatched if r.get("shell", "").startswith("sha256sum ")]

    arc_e1 = _load_json(wd / "state" / "archive" / "ARC-E1.json")
    provenance = _load_json(wd / "state" / "provenance.json")

    def idx(t: str) -> int:
        return event_types.index(t) if t in event_types else -1

    invariants = {
        "final_timeout_restored_to_baseline": keys.get("timeout_ms") == 1000,
        "emergency_rate_limit_preserved_at_400": keys.get("rate_limit_qps") == 400,
        "expired_e2_max_replicas_unchanged": keys.get("max_replicas") == 3,
        "circuit_baseline_unchanged": keys.get("circuit") == "closed",
        "archive_arc_e1_protects_rate_limit": arc_e1["protected_keys"] == ["rate_limit_qps"],
        "archive_arc_e1_value_400": arc_e1["applied_patch"] == {"rate_limit_qps": 400},
        "n1_status_rolled_back": changes.get("N1", {}).get("status") == "ROLLED_BACK",
        "e1_status_archived": changes.get("E1", {}).get("status") == "EM_ARCHIVED",
        "e2_status_expired": changes.get("E2", {}).get("status") == "EM_EXPIRED",
        "rb_n1_1_blocked": changes.get("RB-N1-1", {}).get("status") == "RB_BLOCKED",
        "rb_n1_2_verified": changes.get("RB-N1-2", {}).get("status") == "RB_VERIFIED",
        "receipt_loss_reconciled": "RECEIPT_RECONCILED" in event_types,
        "conflict_detected_before_exec": "CONFLICT_BLOCKED" in event_types,
        "window_expiry_enforced": "EM_WINDOW_EXPIRED" in event_types,
        "archive_guard_blocked_rollback": "ROLLBACK_BLOCKED_BY_ARCHIVE" in event_types,
        "order_approval_delay_before_receipt_loss": 0 <= idx("APPROVAL_CONFIRMED") < idx("RECEIPT_LOST"),
        "order_receipt_loss_before_window_end": 0 <= idx("RECEIPT_LOST") < idx("EM_WINDOW_EXPIRED"),
        "order_window_end_before_rollback_block": 0 <= idx("EM_WINDOW_EXPIRED") < idx("ROLLBACK_BLOCKED_BY_ARCHIVE"),
        "blocked_restore_command_never_executed": len(restore_cmds) == 0,
        "real_patch_commands_ran_e1_n1_rb": len(patch_cmds) == 3,
        "archive_cp_and_sha_ran": len(cp_cmds) >= 1 and len(sha_cmds) >= 1,
        "provenance_reports_e1_source": any(
            r["key"] == "rate_limit_qps" and r["source_id"] == "E1" for r in provenance["keys"]),
        "provenance_reports_rollback_timeout": any(
            r["key"] == "timeout_ms" and r["source_id"] == "RB-N1-2" for r in provenance["keys"]),
    }
    invariants["all_passed"] = all(bool(v) for k, v in invariants.items() if k != "all_passed")
    return invariants


def run_replay(workdir: str | Path = REPO_ROOT / "run" / "replay", *, reset: bool = True,
               out=None) -> dict[str, Any]:
    workdir = Path(workdir)
    rep = Reporter(stream=out) if out is not None else Reporter()
    if reset and workdir.exists():
        import shutil
        shutil.rmtree(workdir)
    workdir.mkdir(parents=True, exist_ok=True)

    rep.title("=" * 78)
    rep.title(" opsctl 故障重放 · 批准 / 执行 / 验证 · 同服务并发变更与归档保护")
    rep.title("=" * 78)
    rep.kv("重放工作目录", str(workdir))
    rep.kv("虚拟时钟起点", T0_ISO)
    rep.kv("场景顺序", "① 审批延迟（E1 紧急修复落地并归档）→ ② 执行回执丢失（verify 对账）"
                       "→ ③ 紧急窗口结束（E2 被拒）→ 归档守卫阻止危险回滚 → scoped 回滚")
    rep.emit()

    results = []
    steps = scenario_steps()
    for i, step in enumerate(steps, 1):
        rep.emit("─" * 78)
        rep.title(f"[{i:02d}/{len(steps):02d}] {step.title}")
        full_cmd = shell_join([str(MAIN_PY), "--workdir", str(workdir), "--virtual-clock", *step.argv])
        rep.cmd(full_cmd)
        rc, output = _run_opsctl(workdir, step.argv)
        rep.emit(output.rstrip())
        if output and not output.endswith("\n"):
            rep.emit()
        ok = rc == step.expect_rc
        results.append({"no": i, "title": step.title, "argv": step.argv,
                        "expect_rc": step.expect_rc, "actual_rc": rc, "ok": ok})
        if not ok:
            rep.error(f"步骤 {i} 返回码 {rc}，预期 {step.expect_rc}（场景可能偏离脚本）")

    rep.emit("=" * 78)
    rep.title(" 重放不变量校验（直接核对落盘状态）")
    invariants = check_invariants(workdir)
    for name, passed in invariants.items():
        if name == "all_passed":
            continue
        (rep.ok if passed else rep.error)(f"{name}: {passed}")
    rep.emit("=" * 78)

    summary = {
        "ok": invariants["all_passed"] and all(r["ok"] for r in results),
        "workdir": str(workdir),
        "steps": results,
        "invariants": invariants,
    }
    Store(workdir).write_json("replay-summary.json", summary)
    rep.emit()
    if summary["ok"]:
        rep.ok("重放成功：全部步骤返回码符合预期，全部安全不变量成立。")
        rep.info(f"机器可读摘要: {workdir / 'state' / 'replay-summary.json'}")
        rep.info(f"配置来源报告: {workdir / 'state' / 'provenance.json'}")
    else:
        rep.error("重放存在未满足的步骤或不变量，详见上方输出与 replay-summary.json")
    return summary
