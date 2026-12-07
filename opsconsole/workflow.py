# -*- coding: utf-8 -*-
"""运维工作流核心：建单、两段确认、紧急门禁、基于生效状态的冲突查找、
执行与回执对账、事后归档、归档保护的回滚守卫与配置来源溯源。

所有函数都接收 Context；领域规则集中在此，CLI 与重放/测试共用同一套实现。
"""
from __future__ import annotations

import copy
import json
from datetime import datetime
from pathlib import Path
from typing import Any

from . import constants as C
from .clock import CST
from .errors import OpsError


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------

def _compact(clock) -> str:
    return clock.iso().replace("-", "").replace(":", "").replace("+", "").replace(" ", "_")


def _close_iso(epoch: int) -> str:
    return datetime.fromtimestamp(epoch, tz=CST).isoformat(timespec="seconds")


def _archive_protecting_key(ctx, key: str) -> dict | None:
    for arc in ctx.store.all_archive_records():
        if key in arc.get("protected_keys", []):
            return arc
    return None


def _conflict_report_path(ctx, name: str, report: dict) -> Path:
    path = ctx.store.save_conflict_report(name, report)
    report["report_path"] = str(path)
    return path


# ---------------------------------------------------------------------------
# 初始化
# ---------------------------------------------------------------------------

def init_lab(ctx) -> dict:
    receipt = ctx.svc.init()
    ctx.store.event(ctx.clock, "LAB_INITIALIZED", detail={"config": receipt.get("config_path")})
    return receipt


# ---------------------------------------------------------------------------
# 建单
# ---------------------------------------------------------------------------

def _targets_from_sets(effective_keys: dict, sets: dict[str, Any]) -> list[dict]:
    targets = []
    for key, to in sets.items():
        if key not in effective_keys:
            raise OpsError(C.EXIT_GATE_DENIED,
                           f"服务 {C.DEFAULT_SERVICE} 没有受管键 '{key}'；可选键: {sorted(effective_keys)}")
        if effective_keys[key] == to:
            raise OpsError(C.EXIT_GATE_DENIED, f"键 '{key}' 当前生效值已经是 {to!r}，无需变更")
        targets.append({"key": key, "from": effective_keys[key], "to": to})
    return targets


def create_normal(ctx, *, cid: str, title: str, sets: dict[str, Any], by: str,
                  reason: str = "") -> dict:
    eff = ctx.svc.show()
    targets = _targets_from_sets(eff["keys"], sets)
    cr = {
        "id": cid,
        "kind": C.KIND_NORMAL,
        "service": C.DEFAULT_SERVICE,
        "title": title,
        "status": C.DRAFT,
        "revision": 1,
        "targets": targets,
        "revisions": [{"revision": 1, "at": ctx.clock.iso(), "by": by,
                       "note": reason, "targets": copy.deepcopy(targets)}],
        "confirmations": {"approval": None, "execution": None},
        "created_at_iso": ctx.clock.iso(),
        "created_by": by,
        "reason": reason,
        "baseline": {"config_version": eff.get("config_version"), "keys": dict(eff["keys"])},
        "baseline_snapshot": None,
        "exec_attempts": [],
        "applied": None,
        "conflict_reports": [],
        "rollbacks": [],
        "archive_id": None,
        "rolled_back_by": None,
        "history": [{"at": ctx.clock.iso(), "event": "CREATED", "by": by}],
    }
    ctx.store.save_change(cr)
    # 建单时的整份基线快照：旧预案可能用它做“整份回滚”，正是归档守卫的检查对象。
    snap = ctx.svc.snapshot(f"baseline-{cid}")
    cr["baseline_snapshot"] = {"path": snap["path"], "sha256": snap["sha256"],
                               "tag": snap["tag"], "index": snap["index"]}
    ctx.store.save_change(cr)
    ctx.store.event(ctx.clock, "CR_CREATED", cr_id=cid, actor=by,
                     detail={"kind": "normal", "title": title, "targets": targets,
                             "baseline_snapshot": snap["path"]})
    return cr


def create_emergency(ctx, *, cid: str, title: str, sets: dict[str, Any], ttl_seconds: int,
                     scope_keys: list[str] | None, by: str, reason: str = "") -> dict:
    if ttl_seconds <= 0:
        raise OpsError(C.EXIT_GATE_DENIED, "紧急窗口时长 ttl 必须为正秒数")
    eff = ctx.svc.show()
    targets = _targets_from_sets(eff["keys"], sets)
    patch = {t["key"]: t["to"] for t in targets}
    keys = scope_keys or list(patch.keys())
    unknown_scope = [k for k in keys if k not in eff["keys"]]
    if unknown_scope:
        raise OpsError(C.EXIT_GATE_DENIED, f"紧急范围包含未知键 {unknown_scope}")
    opened_epoch = ctx.clock.epoch()
    closes_epoch = opened_epoch + int(ttl_seconds)
    cr = {
        "id": cid,
        "kind": C.KIND_EMERGENCY,
        "service": C.DEFAULT_SERVICE,
        "title": title,
        "status": C.EM_ARMED,
        "targets": targets,
        "plan_patch": patch,
        "scope": {"service": C.DEFAULT_SERVICE, "keys": list(keys)},
        "window": {"ttl_seconds": int(ttl_seconds),
                   "opened_epoch": opened_epoch, "opened_at": ctx.clock.iso(),
                   "closes_epoch": closes_epoch, "closes_at": _close_iso(closes_epoch)},
        "created_at_iso": ctx.clock.iso(),
        "created_by": by,
        "reason": reason,
        "baseline": {"config_version": eff.get("config_version"), "keys": dict(eff["keys"])},
        "exec_attempts": [],
        "applied": None,
        "archive_id": None,
        "history": [{"at": ctx.clock.iso(), "event": "EM_CREATED", "by": by}],
    }
    ctx.store.save_change(cr)
    ctx.store.event(ctx.clock, "EM_CREATED", cr_id=cid, actor=by,
                    detail={"title": title, "patch": patch, "scope_keys": keys,
                            "window_closes_at": cr["window"]["closes_at"], "ttl": ttl_seconds})
    return cr


# ---------------------------------------------------------------------------
# 普通变更的两段确认
# ---------------------------------------------------------------------------

def approve(ctx, cid: str, by: str, note: str = "") -> dict:
    cr = ctx.store.load_change(cid)
    if cr.get("kind") != C.KIND_NORMAL:
        raise OpsError(C.EXIT_GATE_DENIED, f"{cid} 不是普通变更单")
    if cr["status"] != C.DRAFT:
        raise OpsError(C.EXIT_GATE_DENIED, f"第一段确认（审批）要求状态 DRAFT，当前为 {cr['status']}")
    cr["confirmations"]["approval"] = {"by": by, "at": ctx.clock.iso(), "note": note,
                                        "revision": cr["revision"]}
    cr["status"] = C.APPROVED
    cr["history"].append({"at": ctx.clock.iso(), "event": "APPROVAL_CONFIRMED", "by": by, "note": note})
    ctx.store.save_change(cr)
    ctx.store.event(ctx.clock, "APPROVAL_CONFIRMED", cr_id=cid, actor=by,
                    detail={"revision": cr["revision"], "note": note})
    return cr


def confirm_execution(ctx, cid: str, by: str, note: str = "") -> dict:
    cr = ctx.store.load_change(cid)
    if cr.get("kind") != C.KIND_NORMAL:
        raise OpsError(C.EXIT_GATE_DENIED, f"{cid} 不是普通变更单")
    approval = cr["confirmations"].get("approval")
    if not approval:
        raise OpsError(C.EXIT_GATE_DENIED, "缺少第一段确认（审批 approve），不能进行第二段执行确认")
    if approval.get("revision") != cr["revision"]:
        raise OpsError(C.EXIT_GATE_DENIED,
                       f"审批针对修订 rev{approval.get('revision')}，当前计划为 rev{cr['revision']}；"
                       "计划已变更，需重新审批")
    if cr["status"] != C.APPROVED:
        raise OpsError(C.EXIT_GATE_DENIED, f"第二段确认要求状态 APPROVED，当前为 {cr['status']}")
    cr["confirmations"]["execution"] = {"by": by, "at": ctx.clock.iso(), "note": note,
                                         "revision": cr["revision"]}
    cr["status"] = C.CONFIRMED
    cr["history"].append({"at": ctx.clock.iso(), "event": "EXECUTION_CONFIRMED", "by": by, "note": note})
    ctx.store.save_change(cr)
    ctx.store.event(ctx.clock, "EXECUTION_CONFIRMED", cr_id=cid, actor=by,
                    detail={"revision": cr["revision"], "note": note})
    return cr


def rebase(ctx, cid: str, drop_keys: list[str], by: str, note: str = "") -> dict:
    """冲突后的计划重整：以当前生效状态为基线，可剔除被紧急修复占用的键；
    计划修订后两段确认全部失效，必须重新确认。"""
    cr = ctx.store.load_change(cid)
    if cr.get("kind") != C.KIND_NORMAL:
        raise OpsError(C.EXIT_GATE_DENIED, f"{cid} 不是普通变更单")
    if cr["status"] not in (C.CONFLICT, C.CONFIRMED, C.APPROVED):
        raise OpsError(C.EXIT_GATE_DENIED, f"当前状态 {cr['status']} 不允许 rebase")
    eff = ctx.svc.show()
    dropped, new_targets = [], []
    for t in cr["targets"]:
        if t["key"] in drop_keys:
            arc = _archive_protecting_key(ctx, t["key"])
            dropped.append({"key": t["key"], "original_to": t["to"],
                            "effective_value": eff["keys"].get(t["key"]),
                            "effective_source": eff.get("last_source"),
                            "archive_id": arc["archive_id"] if arc else None})
            continue
        current = eff["keys"].get(t["key"])
        if current == t["to"]:
            raise OpsError(C.EXIT_GATE_DENIED,
                           f"键 '{t['key']}' 的生效值已经是目标值 {t['to']}，该目标无需保留")
        new_t = dict(t)
        new_t["from"] = current
        new_targets.append(new_t)
    if not new_targets:
        raise OpsError(C.EXIT_GATE_DENIED, "rebase 后计划为空（所有键均被剔除），请直接关闭该变更单")
    cr["revision"] += 1
    cr["targets"] = new_targets
    cr["revisions"].append({"revision": cr["revision"], "at": ctx.clock.iso(), "by": by,
                            "note": note, "targets": copy.deepcopy(new_targets)})
    cr["confirmations"] = {"approval": None, "execution": None}
    cr["status"] = C.DRAFT
    cr["rebase"] = {"at": ctx.clock.iso(), "by": by, "note": note,
                    "dropped": dropped,
                    "rebased_from_effective": {t["key"]: t["from"] for t in new_targets}}
    cr["history"].append({"at": ctx.clock.iso(), "event": "REBASED", "by": by,
                          "note": note, "dropped": dropped})
    ctx.store.save_change(cr)
    ctx.store.event(ctx.clock, "CR_REBASED", cr_id=cid, actor=by,
                    detail={"revision": cr["revision"], "dropped": dropped,
                            "targets": new_targets})
    return cr


# ---------------------------------------------------------------------------
# 基于已生效状态的冲突查找
# ---------------------------------------------------------------------------

def find_conflicts(ctx, cr: dict, *, targets: list[dict] | None = None,
                   patch: dict | None = None) -> tuple[list[dict], dict]:
    """以磁盘上的当前生效配置为准，而不是建单时的快照。"""
    eff = ctx.svc.show()
    targets = targets if targets is not None else cr.get("targets", [])
    patch = patch if patch is not None else {t["key"]: t["to"] for t in targets}
    conflicts: list[dict] = []

    for t in targets:
        key = t["key"]
        if key not in eff.get("keys", {}):
            conflicts.append({"type": C.C_KEY_DRIFT, "key": key,
                              "planned_base": t.get("from"), "current_effective": None,
                              "planned_to": t.get("to"), "effective_source": eff.get("last_source"),
                              "detail": "当前生效配置缺少该键"})
            continue
        current = eff["keys"][key]
        if current != t["from"]:
            arc = _archive_protecting_key(ctx, key)
            conflicts.append({
                "type": C.C_KEY_DRIFT,
                "key": key,
                "planned_base": t["from"],
                "current_effective": current,
                "planned_to": t["to"],
                "effective_source": eff.get("last_source"),
                "archive_id": arc["archive_id"] if arc else None,
                "emergency_cr": arc["source_cr"] if arc else None,
                "detail": "计划基线已过期：该键在本单等待期间被其他已生效变更改动",
            })

    # 归档紧急修复的保护键：任何前向写入若会改变其归档值，都需显式走新变更。
    for arc in ctx.store.all_archive_records():
        for key in arc.get("protected_keys", []):
            if key in patch and patch[key] != arc.get("applied_patch", {}).get(key):
                if not any(c["key"] == key and c["type"] == C.C_KEY_DRIFT for c in conflicts):
                    conflicts.append({
                        "type": C.C_ARCHIVE_PROTECTED_KEY,
                        "key": key,
                        "archive_id": arc["archive_id"],
                        "emergency_cr": arc["source_cr"],
                        "archived_value": arc.get("applied_patch", {}).get(key),
                        "incoming_value": patch[key],
                        "detail": "该键由事后归档的紧急修复保护，普通变更不得静默覆盖",
                    })
    return conflicts, eff


def _block_with_conflict(ctx, cr, conflicts: list[dict], *, stage: str, code: int,
                         message: str, extra: dict | None = None):
    report = {"kind": "conflict", "stage": stage, "cr_id": cr["id"],
              "at": ctx.clock.iso(), "conflicts": conflicts}
    if extra:
        report.update(extra)
    name = f"{cr['id']}-{stage}-{_compact(ctx.clock)}"
    _conflict_report_path(ctx, name, report)
    cr.setdefault("conflict_reports", []).append(report["report_path"])
    ctx.store.save_change(cr)
    ctx.store.event(ctx.clock, "CONFLICT_BLOCKED", cr_id=cr["id"],
                    detail={"stage": stage, "types": [c["type"] for c in conflicts],
                            "report": report["report_path"]})
    raise OpsError(code, message, report)


# ---------------------------------------------------------------------------
# 执行
# ---------------------------------------------------------------------------

def execute(ctx, cid: str, *, fault: str | None = None, break_glass: bool = False,
            by: str = "") -> dict:
    cr = ctx.store.load_change(cid)
    if cr["kind"] == C.KIND_EMERGENCY:
        return _execute_emergency(ctx, cr, fault=fault, break_glass=break_glass, by=by)
    return _execute_normal(ctx, cr, fault=fault)


def _execute_normal(ctx, cr: dict, *, fault: str | None) -> dict:
    cid = cr["id"]
    if cr["status"] == C.RECEIPT_UNKNOWN:
        raise OpsError(C.EXIT_GATE_DENIED,
                       f"{cid} 存在回执丢失的未对账执行，请先运行 `opsctl verify {cid}` "
                       "以已生效状态对账；禁止在未对账前盲目重复执行")
    if cr["status"] != C.CONFIRMED:
        raise OpsError(C.EXIT_GATE_DENIED,
                       f"普通变更需两段确认齐备且状态为 CONFIRMED（当前 {cr['status']}）")
    conf = cr.get("confirmations", {})
    if not conf.get("approval") or not conf.get("execution"):
        raise OpsError(C.EXIT_GATE_DENIED, "两段确认（approve + confirm）未齐备，拒绝执行")
    if conf["approval"].get("revision") != cr["revision"] or \
            conf["execution"].get("revision") != cr["revision"]:
        raise OpsError(C.EXIT_GATE_DENIED, "计划修订后确认已失效，请重新完成两段确认")

    conflicts, _eff = find_conflicts(ctx, cr)
    if conflicts:
        cr["status"] = C.CONFLICT
        _block_with_conflict(
            ctx, cr, conflicts, stage="exec", code=C.EXIT_CONFLICT,
            message=f"基于已生效状态发现 {len(conflicts)} 处冲突，{cid} 执行已阻止（未运行任何变更命令）；"
                    "请 rebase 重整计划后重新确认")

    patch = {t["key"]: t["to"] for t in cr["targets"]}
    attempt_no = len(cr.get("exec_attempts", [])) + 1
    snap = ctx.svc.snapshot(f"pre-{cid}-a{attempt_no}")
    outcome = ctx.svc.patch(patch, cid, cr.get("title", ""), fault=fault)

    if isinstance(outcome, dict) and outcome.get("_receipt_lost"):
        attempt = {"attempt": attempt_no, "at": ctx.clock.iso(), "patch": patch,
                   "snapshot": snap, "fault": fault, "receipt": "lost",
                   "raw_rc": outcome["_raw_rc"], "cmd_id": outcome["_result"].cmd_id}
        cr.setdefault("exec_attempts", []).append(attempt)
        cr["status"] = C.RECEIPT_UNKNOWN
        cr["history"].append({"at": ctx.clock.iso(), "event": "RECEIPT_LOST", "attempt": attempt_no})
        ctx.store.save_change(cr)
        ctx.store.event(ctx.clock, "RECEIPT_LOST", cr_id=cid,
                        detail={"attempt": attempt_no, "cmd_id": attempt["cmd_id"],
                                "raw_rc": attempt["raw_rc"]})
        raise OpsError(C.EXIT_RECEIPT_UNKNOWN,
                       f"{cid} 第 {attempt_no} 次执行的实际命令已派发，但执行回执丢失；"
                       f"请运行 `opsctl verify {cid}` 依据生效配置与效果台账对账",
                       {"kind": "receipt_lost", "cr_id": cid, "attempt": attempt_no},
                       level="warn")

    receipt = outcome
    receipt_path = ctx.store.write_receipt(f"{cid}-attempt{attempt_no}.json", receipt)
    attempt = {"attempt": attempt_no, "at": ctx.clock.iso(), "patch": patch,
               "snapshot": snap, "receipt": "ok", "receipt_path": str(receipt_path),
               "effect_seq": receipt["seq"], "cmd_id": ctx.runner.last_cmd_id}
    cr.setdefault("exec_attempts", []).append(attempt)
    cr["applied"] = {"revision": cr["revision"], "patch": patch,
                     "effect_seq": receipt["seq"], "receipt_path": str(receipt_path),
                     "snapshot": snap, "applied_at": ctx.clock.iso(),
                     "cmd_id": ctx.runner.last_cmd_id}
    cr["status"] = C.APPLIED
    cr["history"].append({"at": ctx.clock.iso(), "event": "EXECUTED_APPLIED",
                          "attempt": attempt_no, "effect_seq": receipt["seq"]})
    ctx.store.save_change(cr)
    ctx.store.event(ctx.clock, "EXECUTED_APPLIED", cr_id=cid,
                    detail={"attempt": attempt_no, "effect_seq": receipt["seq"], "patch": patch})
    return {"cr": cr, "receipt": receipt}


def _execute_emergency(ctx, cr: dict, *, fault: str | None, break_glass: bool, by: str) -> dict:
    cid = cr["id"]
    if not break_glass:
        raise OpsError(C.EXIT_EMERGENCY_DENIED,
                       f"紧急变更 {cid} 属于破窗操作，执行必须显式携带 --break-glass 并记录操作人")
    if cr["status"] == C.EM_ARCHIVED:
        raise OpsError(C.EXIT_GATE_DENIED, f"{cid} 已执行并归档（{cr.get('archive_id')}），无需重复执行")
    if cr["status"] != C.EM_ARMED:
        raise OpsError(C.EXIT_GATE_DENIED, f"紧急单 {cid} 当前状态 {cr['status']}，不可执行")

    window = cr["window"]
    if ctx.clock.epoch() > window["closes_epoch"]:
        cr["status"] = C.EM_EXPIRED
        cr["history"].append({"at": ctx.clock.iso(), "event": "EM_WINDOW_EXPIRED"})
        ctx.store.save_change(cr)
        ctx.store.event(ctx.clock, "EM_WINDOW_EXPIRED", cr_id=cid, actor=by,
                        detail={"closes_at": window["closes_at"], "now": ctx.clock.iso()})
        report = {"kind": "emergency_denied", "stage": "emergency-window-gate",
                  "cr_id": cid, "at": ctx.clock.iso(), "reason": C.C_WINDOW_EXPIRED,
                  "opened_at": window["opened_at"], "closes_at": window["closes_at"],
                  "now": ctx.clock.iso(), "ttl_seconds": window["ttl_seconds"],
                  "conflicts": [{"type": C.C_WINDOW_EXPIRED, "key": None,
                                "detail": "紧急授权窗口已结束，执行命令未派发"}],
                  "note": "紧急授权窗口已结束，执行命令未派发"}
        _conflict_report_path(ctx, f"{cid}-window-expired-{_compact(ctx.clock)}", report)
        raise OpsError(C.EXIT_EMERGENCY_DENIED,
                       f"紧急窗口已于 {window['closes_at']} 结束（当前 {ctx.clock.iso()}）；"
                       f"{cid} 标记为 EXPIRED，执行被拒绝且未运行任何命令", report)

    patch = cr["plan_patch"]
    scope_keys = set(cr["scope"]["keys"])
    out_of_scope = [k for k in patch if k not in scope_keys]
    if out_of_scope:
        report = {"kind": "emergency_denied", "stage": "emergency-scope-gate",
                  "cr_id": cid, "at": ctx.clock.iso(), "reason": C.C_SCOPE_VIOLATION,
                  "out_of_scope_keys": out_of_scope, "scope_keys": sorted(scope_keys),
                  "now": ctx.clock.iso(),
                  "conflicts": [{"type": C.C_SCOPE_VIOLATION, "key": k} for k in out_of_scope]}
        _conflict_report_path(ctx, f"{cid}-scope-violation-{_compact(ctx.clock)}", report)
        raise OpsError(C.EXIT_EMERGENCY_DENIED,
                       f"变更键 {out_of_scope} 超出紧急范围 {sorted(scope_keys)}，执行被拒绝", report)

    conflicts, _eff = find_conflicts(ctx, cr, targets=cr["targets"], patch=patch)
    if conflicts:
        cr["status"] = C.CONFLICT
        _block_with_conflict(
            ctx, cr, conflicts, stage="em-exec", code=C.EXIT_CONFLICT,
            message=f"紧急变更 {cid} 在已生效状态上发现 {len(conflicts)} 处冲突，执行已阻止")

    attempt_no = len(cr.get("exec_attempts", [])) + 1
    snap = ctx.svc.snapshot(f"pre-{cid}-a{attempt_no}")
    outcome = ctx.svc.patch(patch, cid, cr.get("title", ""), fault=fault)

    if isinstance(outcome, dict) and outcome.get("_receipt_lost"):
        attempt = {"attempt": attempt_no, "at": ctx.clock.iso(), "patch": patch,
                   "snapshot": snap, "receipt": "lost", "raw_rc": outcome["_raw_rc"]}
        cr.setdefault("exec_attempts", []).append(attempt)
        cr["status"] = C.RECEIPT_UNKNOWN
        ctx.store.save_change(cr)
        ctx.store.event(ctx.clock, "RECEIPT_LOST", cr_id=cid, detail={"attempt": attempt_no})
        raise OpsError(C.EXIT_RECEIPT_UNKNOWN,
                       f"紧急执行 {cid} 回执丢失，请运行 `opsctl verify {cid}` 对账",
                       {"kind": "receipt_lost", "cr_id": cid}, level="warn")

    receipt = outcome
    receipt_path = ctx.store.write_receipt(f"{cid}-attempt{attempt_no}.json", receipt)
    cr.setdefault("exec_attempts", []).append(
        {"attempt": attempt_no, "at": ctx.clock.iso(), "patch": patch, "snapshot": snap,
         "receipt": "ok", "receipt_path": str(receipt_path), "effect_seq": receipt["seq"]})
    cr["applied"] = {"patch": patch, "effect_seq": receipt["seq"],
                     "receipt_path": str(receipt_path), "snapshot": snap,
                     "applied_at": ctx.clock.iso()}
    cr["status"] = C.EM_APPLIED
    cr["history"].append({"at": ctx.clock.iso(), "event": "EM_APPLIED", "effect_seq": receipt["seq"]})
    ctx.store.save_change(cr)
    ctx.store.event(ctx.clock, "EM_APPLIED", cr_id=cid, actor=by,
                    detail={"effect_seq": receipt["seq"], "patch": patch,
                            "window_closes_at": window["closes_at"]})
    return {"cr": cr, "receipt": receipt}


# ---------------------------------------------------------------------------
# 验证与回执对账（以已生效状态为准）
# ---------------------------------------------------------------------------

def verify(ctx, cid: str) -> dict:
    cr = ctx.store.load_change(cid)
    if cr.get("kind") == C.KIND_ROLLBACK:
        return _verify_rollback(ctx, cr)

    if cr["kind"] == C.KIND_EMERGENCY:
        expected_patch = cr["plan_patch"]
        good_status = C.EM_VERIFIED
    else:
        if cr["status"] == C.RECEIPT_UNKNOWN:
            # 回执丢失路径没有写 applied；以最后一次真实派发的补丁作为对账预期。
            if not cr.get("exec_attempts"):
                raise OpsError(C.EXIT_GATE_DENIED, f"{cid} 状态为 RECEIPT_UNKNOWN 但缺少执行尝试记录")
            expected_patch = cr["exec_attempts"][-1]["patch"]
        elif cr.get("applied"):
            expected_patch = cr["applied"]["patch"]
        else:
            raise OpsError(C.EXIT_GATE_DENIED, f"{cid} 尚未成功执行，没有可验证的生效结果")
        good_status = C.VERIFIED

    eff = ctx.svc.show()
    effects = ctx.svc.effects(source=cid)
    matched = [e for e in effects
               if e.get("type") == "patch"
               and all(e.get("after", {}).get(k) == v for k, v in expected_patch.items())]
    mismatch = {k: {"expected": v, "effective": eff.get("keys", {}).get(k)}
                for k, v in expected_patch.items()
                if eff.get("keys", {}).get(k) != v}

    if mismatch or not matched:
        cr["status"] = "VERIFY_FAILED"
        ctx.store.save_change(cr)
        ctx.store.event(ctx.clock, "VERIFY_FAILED", cr_id=cid, detail={"mismatch": mismatch})
        raise OpsError(C.EXIT_VERIFY_FAILED,
                       f"验证未通过：生效状态与预期不符 {mismatch or '效果台账中缺少对应记录'}",
                       {"kind": "verify_failed", "cr_id": cid, "mismatch": mismatch})

    evidence = matched[-1]
    reconciled = cr["status"] == C.RECEIPT_UNKNOWN
    recon_path = None
    if reconciled:
        attempt = cr["exec_attempts"][-1]
        recon = {
            "reconstructed_at": ctx.clock.iso(),
            "method": "以当前生效配置 config.json 与服务效果台账 effects.jsonl 对账重建回执",
            "cr_id": cid,
            "original_attempt": attempt,
            "evidence_effect_seq": evidence["seq"],
            "evidence_version": evidence["version"],
            "command_that_actually_ran":
                f"testsvc patch --patch {json.dumps(expected_patch, ensure_ascii=False, sort_keys=True)} "
                f"--source {cid}",
            "before": evidence.get("before"),
            "after": evidence.get("after"),
            "note": "回执丢失但命令已生效；未重复执行变更，仅依据生效证据重建回执",
        }
        recon_path = ctx.store.write_receipt(
            f"{cid}-attempt{attempt['attempt']}.reconstructed.json", recon)
        attempt["receipt"] = "reconstructed"
        attempt["reconstructed_receipt_path"] = str(recon_path)
        # 对账成立后补写 applied，使后续回滚/溯源链路完整（来源标记为重建）。
        cr["applied"] = {
            "revision": cr["revision"], "patch": expected_patch,
            "effect_seq": evidence["seq"], "reconstructed_from_lost_receipt": True,
            "receipt_path": str(recon_path), "snapshot": attempt.get("snapshot"),
            "applied_at": attempt.get("at", ctx.clock.iso()),
        }
        ctx.store.event(ctx.clock, "RECEIPT_RECONCILED", cr_id=cid,
                         detail={"effect_seq": evidence["seq"], "receipt": str(recon_path)})

    cr["status"] = good_status
    cr["verified_at"] = ctx.clock.iso()
    cr["verification"] = {
        "ok": True, "effect_seq": evidence["seq"], "version": evidence["version"],
        "reconciled_from_lost_receipt": reconciled,
        "reconstructed_receipt": str(recon_path) if recon_path else None,
        "before": evidence.get("before"), "after": evidence.get("after"),
    }
    cr["history"].append({"at": ctx.clock.iso(), "event": "VERIFIED",
                          "reconciled": reconciled, "effect_seq": evidence["seq"]})
    ctx.store.save_change(cr)
    ctx.store.event(ctx.clock, "VERIFIED", cr_id=cid,
                    detail={"effect_seq": evidence["seq"], "reconciled": reconciled})
    return {"cr": cr, "evidence": evidence, "reconciled": reconciled}


def _verify_rollback(ctx, rb: dict) -> dict:
    """回滚在执行函数内已同步校验；这里提供统一入口。"""
    if rb.get("status") == RB_VERIFIED:
        return {"rb": rb, "reconciled": False}
    raise OpsError(C.EXIT_GATE_DENIED, f"回滚单 {rb['id']} 状态为 {rb['status']}，无可验证结果")


# ---------------------------------------------------------------------------
# 事后归档（紧急修复成为受保护的生效基线）
# ---------------------------------------------------------------------------

def archive_emergency(ctx, cid: str, by: str = "archive-bot") -> dict:
    cr = ctx.store.load_change(cid)
    if cr.get("kind") != C.KIND_EMERGENCY:
        raise OpsError(C.EXIT_GATE_DENIED, f"{cid} 不是紧急变更单，无法按紧急修复归档")
    if cr["status"] == C.EM_ARCHIVED and cr.get("archive_id"):
        return ctx.store.load_archive(cr["archive_id"])
    if cr["status"] != C.EM_VERIFIED:
        raise OpsError(C.EXIT_GATE_DENIED,
                       f"紧急修复必须先 verify 通过（当前 {cr['status']}）才能事后归档")

    arc_id = f"ARC-{cid}"
    effects = [e for e in ctx.svc.effects(source=cid) if e.get("type") == "patch"]
    if not effects:
        raise OpsError(C.EXIT_FAILED, f"效果台账中找不到 {cid} 的 patch 记录")
    effect = effects[-1]
    eff = ctx.svc.show()

    # 归档动作本身也是真实命令：固化修复后配置 + 计算指纹。
    post_path = ctx.store.archive_snapshots_dir / f"{arc_id}.post.json"
    cp_res = ctx.runner.run(["cp", str(ctx.svc.config_path), str(post_path)],
                            purpose=f"归档 {arc_id}：固化紧急修复后配置")
    if cp_res.rc != 0:
        raise OpsError(C.EXIT_FAILED, f"归档复制失败: {cp_res.stderr}")
    sha_res = ctx.runner.run(["sha256sum", str(post_path)], purpose=f"归档 {arc_id}：计算快照指纹")
    if sha_res.rc != 0 or not sha_res.stdout.strip():
        raise OpsError(C.EXIT_FAILED, f"sha256sum 失败: {sha_res.stderr}")
    sha = sha_res.stdout.split()[0]

    record = {
        "archive_id": arc_id,
        "kind": "emergency-fix-archive",
        "immutable": True,
        "source_cr": cid,
        "title": cr.get("title"),
        "service": cr["service"],
        "protected_keys": list(cr["plan_patch"].keys()),
        "applied_patch": dict(cr["plan_patch"]),
        "effective_keys_snapshot": dict(eff["keys"]),
        "effect_seq": effect["seq"],
        "config_version": effect["version"],
        "window": cr.get("window"),
        "archived_at": ctx.clock.iso(),
        "archived_by": by,
        "post_snapshot": str(post_path),
        "post_sha256": sha,
        "pre_snapshot": (cr.get("applied") or {}).get("snapshot", {}).get("path"),
        "policy": "归档保护键不得被后续普通回滚的整份快照恢复静默改回；"
                  "如需变更必须新建经两段确认的普通变更或新的紧急变更",
    }
    ctx.store.save_archive(record)
    cr["status"] = C.EM_ARCHIVED
    cr["archive_id"] = arc_id
    cr["archived_at"] = ctx.clock.iso()
    cr["history"].append({"at": ctx.clock.iso(), "event": "ARCHIVED", "archive_id": arc_id})
    ctx.store.save_change(cr)
    ctx.store.event(ctx.clock, "EM_ARCHIVED", cr_id=cid, actor=by,
                    detail={"archive_id": arc_id, "protected_keys": record["protected_keys"],
                            "post_sha256": sha})
    return record


# ---------------------------------------------------------------------------
# 回滚与归档守卫
# ---------------------------------------------------------------------------

def _guard_snapshot_vs_archives(ctx, snap_path: str) -> tuple[list[dict], dict, dict]:
    snap_path = Path(snap_path)
    if not snap_path.is_file():
        raise OpsError(C.EXIT_NOT_FOUND, f"快照文件不存在: {snap_path}")
    snap = json.loads(snap_path.read_text(encoding="utf-8"))
    eff = ctx.svc.show()  # 基于当前已生效状态判断
    blocks: list[dict] = []
    for arc in ctx.store.all_archive_records():
        for key in arc.get("protected_keys", []):
            if key not in snap.get("keys", {}):
                continue
            stale_value = snap["keys"][key]
            current_value = eff.get("keys", {}).get(key)
            archived_value = arc.get("applied_patch", {}).get(key)
            if stale_value != current_value:
                blocks.append({
                    "type": C.C_ARCHIVE_PROTECTED_REVERT,
                    "key": key,
                    "archive_id": arc["archive_id"],
                    "emergency_cr": arc["source_cr"],
                    "window_closes_at": (arc.get("window") or {}).get("closes_at"),
                    "archived_value": archived_value,
                    "current_effective": current_value,
                    "snapshot_value": stale_value,
                    "snapshot_path": str(snap_path),
                    "detail": "该快照早于（或不包含）归档紧急修复，整份恢复会把保护键改回旧值",
                })
    return blocks, eff, snap


def _guard_patch_vs_archives(ctx, patch: dict) -> list[dict]:
    blocks = []
    for arc in ctx.store.all_archive_records():
        for key in arc.get("protected_keys", []):
            if key in patch and patch[key] != arc.get("applied_patch", {}).get(key):
                blocks.append({
                    "type": C.C_ARCHIVE_PROTECTED_KEY,
                    "key": key,
                    "archive_id": arc["archive_id"],
                    "emergency_cr": arc["source_cr"],
                    "archived_value": arc.get("applied_patch", {}).get(key),
                    "rollback_value": patch[key],
                    "detail": "回滚计划会覆盖归档紧急修复的保护键",
                })
    return blocks


def rollback(ctx, cr_id: str, *, mode: str = C.ROLLBACK_SCOPED, by: str = "",
              reason: str = "") -> dict:
    cr = ctx.store.load_change(cr_id)
    if cr.get("kind") != C.KIND_NORMAL:
        raise OpsError(C.EXIT_GATE_DENIED, f"回滚目标 {cr_id} 不是普通变更单")
    if cr["status"] == C.ROLLED_BACK:
        raise OpsError(C.EXIT_GATE_DENIED, f"{cr_id} 已回滚（{cr.get('rolled_back_by')}），请勿重复回滚")
    if cr["status"] not in (C.VERIFIED, C.APPLIED):
        raise OpsError(C.EXIT_GATE_DENIED,
                       f"回滚要求原变更已验证生效（当前 {cr['status']}）")
    if not cr.get("applied"):
        raise OpsError(C.EXIT_GATE_DENIED, f"{cr_id} 没有已生效的执行记录，无可回滚内容")

    rb_id = ctx.store.next_rollback_id(cr_id)
    rb = {
        "id": rb_id, "kind": C.KIND_ROLLBACK, "rollback_of": cr_id, "mode": mode,
        "status": C.RB_PLANNED, "created_at_iso": ctx.clock.iso(), "by": by,
        "reason": reason, "plan_patch": None, "snapshot": None,
        "guard_report": None, "result": None,
    }
    ctx.store.save_change(rb)
    ctx.store.event(ctx.clock, "ROLLBACK_CREATED", cr_id=rb_id, actor=by,
                    detail={"rollback_of": cr_id, "mode": mode, "reason": reason})

    # ---- 整份快照类回滚：归档守卫（核心安全属性）----
    if mode in (C.ROLLBACK_BASELINE_SNAPSHOT, C.ROLLBACK_PRE_APPLY_SNAPSHOT):
        if mode == C.ROLLBACK_BASELINE_SNAPSHOT:
            snap_path = (cr.get("baseline_snapshot") or {}).get("path")
            mode_label = "建单基线快照（旧预案的整份恢复）"
        else:
            snap_path = (cr.get("applied") or {}).get("snapshot", {}).get("path")
            mode_label = "执行前新鲜快照"
        if not snap_path:
            raise OpsError(C.EXIT_GATE_DENIED, f"{cr_id} 缺少 {mode} 所需快照")
        rb["snapshot"] = snap_path
        blocks, eff, _snap = _guard_snapshot_vs_archives(ctx, snap_path)
        would_run = f"testsvc restore --snapshot {snap_path} --source {rb_id}"
        for b in blocks:
            b["would_run"] = would_run
        if blocks:
            report = {"kind": "conflict", "stage": "rollback-archive-guard",
                      "rb_id": rb_id, "cr_id": cr_id, "mode": mode, "mode_label": mode_label,
                      "at": ctx.clock.iso(), "conflicts": blocks, "would_run": would_run}
            _conflict_report_path(ctx, f"{rb_id}-archive-guard-{_compact(ctx.clock)}", report)
            rb["status"] = C.RB_BLOCKED
            rb["guard_report"] = report
            ctx.store.save_change(rb)
            cr.setdefault("rollbacks", []).append({"id": rb_id, "status": C.RB_BLOCKED, "mode": mode})
            ctx.store.save_change(cr)
            ctx.store.event(ctx.clock, "ROLLBACK_BLOCKED_BY_ARCHIVE", cr_id=rb_id, actor=by,
                            detail={"report": report["report_path"],
                                    "protected_keys": [b["key"] for b in blocks]})
            raise OpsError(C.EXIT_ARCHIVE_BLOCKED,
                           f"回滚 {rb_id}（{mode_label}）会把 {[b['key'] for b in blocks]} "
                           f"改回旧值并覆盖已归档紧急修复，守卫已阻止；被阻止的命令: {would_run}",
                           report)
        receipt = ctx.svc.restore(snap_path, rb_id,
                                  note=f"回滚 {cr_id}（{mode}）：{reason}")
        after = ctx.svc.show()
        ok = all(after.get("keys", {}).get(k) == v for k, v in _snap["keys"].items())
        if not ok:
            rb["status"] = "VERIFY_FAILED"
            ctx.store.save_change(rb)
            raise OpsError(C.EXIT_VERIFY_FAILED, "快照恢复后校验失败")
        rb["status"] = C.RB_VERIFIED
        rb["result"] = {"receipt": receipt, "verified_at": ctx.clock.iso()}
        ctx.store.save_change(rb)
        _finish_rollback(ctx, cr, rb, mode)
        return rb

    # ---- 键级 scoped 回滚（默认安全路径）：只逆向本单实际生效的键 ----
    applied = cr["applied"]
    effects = ctx.svc.effects(source=cr_id)
    effect = next((e for e in effects if e.get("seq") == applied["effect_seq"]), None)
    if effect is None:
        raise OpsError(C.EXIT_FAILED, f"找不到 {cr_id} effect #{applied['effect_seq']}")
    reverse_patch = {k: effect["before"][k] for k in applied["patch"]}

    eff = ctx.svc.show()
    drift = []
    for key, old_value in reverse_patch.items():
        if eff.get("keys", {}).get(key) != applied["patch"][key]:
            drift.append({"type": C.C_ROLLBACK_BASE_DRIFT, "key": key,
                          "expected_after_cr": applied["patch"][key],
                          "current_effective": eff.get("keys", {}).get(key)})
    if drift:
        report = {"kind": "conflict", "stage": "rollback-effective-check",
                  "rb_id": rb_id, "cr_id": cr_id, "at": ctx.clock.iso(), "conflicts": drift}
        _conflict_report_path(ctx, f"{rb_id}-drift-{_compact(ctx.clock)}", report)
        rb["status"] = C.RB_BLOCKED
        rb["guard_report"] = report
        ctx.store.save_change(rb)
        raise OpsError(C.EXIT_CONFLICT,
                       f"回滚基线已漂移：{[d['key'] for d in drift]} 在 {cr_id} 生效后又被改动，"
                       "请基于当前生效状态重新规划回滚", report)

    blocks = _guard_patch_vs_archives(ctx, reverse_patch)
    would_run = (f"testsvc patch --patch {json.dumps(reverse_patch, ensure_ascii=False, sort_keys=True)} "
                 f"--source {rb_id}")
    for b in blocks:
        b["would_run"] = would_run
    if blocks:
        report = {"kind": "conflict", "stage": "rollback-archive-guard",
                  "rb_id": rb_id, "cr_id": cr_id, "mode": mode, "at": ctx.clock.iso(),
                  "conflicts": blocks, "would_run": would_run}
        _conflict_report_path(ctx, f"{rb_id}-archive-guard-{_compact(ctx.clock)}", report)
        rb["status"] = C.RB_BLOCKED
        rb["guard_report"] = report
        rb["plan_patch"] = reverse_patch
        ctx.store.save_change(rb)
        cr.setdefault("rollbacks", []).append({"id": rb_id, "status": C.RB_BLOCKED, "mode": mode})
        ctx.store.save_change(cr)
        ctx.store.event(ctx.clock, "ROLLBACK_BLOCKED_BY_ARCHIVE", cr_id=rb_id, actor=by,
                        detail={"report": report["report_path"], "keys": list(reverse_patch)})
        raise OpsError(C.EXIT_ARCHIVE_BLOCKED,
                       f"scoped 回滚计划触及归档保护键 {[b['key'] for b in blocks]}，已阻止", report)

    rb["plan_patch"] = reverse_patch
    ctx.store.save_change(rb)
    snap = ctx.svc.snapshot(f"pre-{rb_id}")
    rb["snapshot"] = snap["path"]
    receipt = ctx.svc.patch(reverse_patch, rb_id, f"scoped rollback of {cr_id}: {reason}")
    after = ctx.svc.show()
    if any(after.get("keys", {}).get(k) != v for k, v in reverse_patch.items()):
        rb["status"] = "VERIFY_FAILED"
        ctx.store.save_change(rb)
        raise OpsError(C.EXIT_VERIFY_FAILED, f"scoped 回滚后校验失败: 预期 {reverse_patch}")
    rb["status"] = C.RB_VERIFIED
    rb["result"] = {"receipt": receipt, "snapshot": snap, "verified_at": ctx.clock.iso()}
    ctx.store.save_change(rb)
    _finish_rollback(ctx, cr, rb, mode)
    return rb


def _finish_rollback(ctx, cr: dict, rb: dict, mode: str) -> None:
    cr["status"] = C.ROLLED_BACK
    cr["rolled_back_by"] = rb["id"]
    cr["rolled_back_at"] = ctx.clock.iso()
    cr.setdefault("rollbacks", []).append({"id": rb["id"], "status": C.RB_VERIFIED, "mode": mode})
    cr["history"].append({"at": ctx.clock.iso(), "event": "ROLLED_BACK", "by": rb["id"], "mode": mode})
    ctx.store.save_change(cr)
    ctx.store.event(ctx.clock, "ROLLBACK_VERIFIED", cr_id=rb["id"],
                     detail={"rollback_of": cr["id"], "mode": mode,
                             "plan_patch": rb.get("plan_patch"), "snapshot": rb.get("snapshot")})
    ctx.store.event(ctx.clock, "CR_ROLLED_BACK", cr_id=cr["id"],
                    detail={"by_rollback": rb["id"], "mode": mode})


# ---------------------------------------------------------------------------
# 配置来源溯源
# ---------------------------------------------------------------------------

def build_provenance(ctx) -> dict:
    eff = ctx.svc.show()
    effects = ctx.svc.effects()
    archives = {a["source_cr"]: a for a in ctx.store.all_archive_records()}
    changes = {c["id"]: c for c in ctx.store.list_changes()}

    last_effect: dict[str, dict] = {}
    for rec in effects:
        # patch 记录的 after 是整份键快照，但只有 rec["patch"] 中的键是本次实际改动；
        # restore 是整份恢复，after 的全部键都归属于该恢复来源。
        if rec.get("type") == "restore":
            touched = list((rec.get("after") or {}).keys())
        else:
            touched = list((rec.get("patch") or {}).keys())
        for key in touched:
            last_effect[key] = rec

    rows = []
    for key, value in eff.get("keys", {}).items():
        rec = last_effect.get(key)
        if rec is None:
            source_id = "BASELINE"
            source_label = "基线配置（testsvc init 写入）"
            evidence = "config.json 初始版本 v1，无效果台账记录"
        else:
            source_id = rec["source"]
            ch = changes.get(source_id)
            if source_id.startswith("RB-") and ch and ch.get("kind") == C.KIND_ROLLBACK:
                source_label = (f"回滚单 {source_id}（{ch.get('mode')}，"
                                f"回滚 {ch.get('rollback_of')}）")
            elif ch and ch.get("kind") == C.KIND_EMERGENCY:
                arc = archives.get(source_id)
                source_label = f"紧急变更 {source_id}《{ch.get('title')}》"
                if arc:
                    source_label += f" → 事后归档 {arc['archive_id']}（保护键 {arc['protected_keys']}）"
            elif ch:
                source_label = f"普通变更 {source_id}《{ch.get('title')}》"
                if ch.get("status") == C.ROLLED_BACK:
                    source_label += f"（已由 {ch.get('rolled_back_by')} 回滚）"
            else:
                source_label = f"来源单号 {source_id}"
            evidence = f"effects.jsonl #{rec['seq']} → config v{rec['version']} @ {rec['ts']}"
        rows.append({"key": key, "value": value, "source_id": source_id,
                     "source": source_label, "evidence": evidence})

    expired = [{"id": c["id"], "title": c.get("title"), "window_closes_at": c["window"]["closes_at"],
                "status": c["status"]}
               for c in ctx.store.list_changes()
               if c.get("kind") == C.KIND_EMERGENCY and c["status"] == C.EM_EXPIRED]
    blocked = [{"id": c["id"], "rollback_of": c.get("rollback_of"), "mode": c.get("mode"),
                "status": c["status"],
                "blocked_keys": [x.get("key") for x in (c.get("guard_report") or {}).get("conflicts", [])]}
               for c in ctx.store.list_changes() if c.get("kind") == C.KIND_ROLLBACK and c["status"] == C.RB_BLOCKED]

    report = {
        "generated_at": ctx.clock.iso(),
        "service": C.DEFAULT_SERVICE,
        "config_path": str(ctx.svc.config_path),
        "config_version": eff.get("config_version"),
        "effective_source_field": eff.get("last_source"),
        "keys": rows,
        "archives": [{"archive_id": a["archive_id"], "source_cr": a["source_cr"],
                      "protected_keys": a["protected_keys"], "archived_at": a["archived_at"],
                      "post_sha256": a["post_sha256"]}
                     for a in ctx.store.all_archive_records()],
        "expired_emergency": expired,
        "blocked_rollbacks": blocked,
    }
    ctx.store.write_json("provenance.json", report)
    return report


# ---------------------------------------------------------------------------
# 仪表盘
# ---------------------------------------------------------------------------

def dashboard(ctx) -> dict:
    eff = ctx.svc.show() if ctx.svc.config_path.exists() else None
    changes = ctx.store.list_changes()
    return {
        "clock": {"mode": ctx.clock.mode, "now": ctx.clock.iso(), "epoch": ctx.clock.epoch()},
        "workdir": str(ctx.workdir),
        "service": C.DEFAULT_SERVICE,
        "effective": eff,
        "changes": [{"id": c["id"], "kind": c.get("kind"), "status": c.get("status"),
                     "title": c.get("title"), "created_at": c.get("created_at_iso"),
                     "rollback_of": c.get("rollback_of")} for c in changes],
        "archives": ctx.store.list_archives(),
        "conflict_reports": len(ctx.store.list_conflict_reports()),
    }
