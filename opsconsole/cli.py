# -*- coding: utf-8 -*-
"""opsctl 命令行入口：批准 / 执行 / 验证 / 紧急变更 / 归档 / 回滚守卫 / 溯源 / 重放。"""
from __future__ import annotations

import argparse
import shlex
import sys
from typing import Any
from pathlib import Path

from . import constants as C
from . import workflow
from .clock import parse_value
from .context import Context, REPO_ROOT, REPLAY_WORKDIR
from .errors import OpsError
from .render import Reporter


# ---------------------------------------------------------------------------
# 参数解析
# ---------------------------------------------------------------------------

def _set_pair(values: list[str]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for item in values or []:
        if "=" not in item:
            raise argparse.ArgumentTypeError(f"--set 需要 key=value 形式，收到 {item!r}")
        key, raw = item.split("=", 1)
        out[key.strip()] = parse_value(raw)
    return out


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="opsctl",
        description="运维控制台：普通变更两段确认、紧急变更时限/范围、生效状态冲突查找、"
                    "事后归档与回滚守卫、故障重放与配置来源溯源",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--workdir", default=None,
                        help="控制台工作目录（默认 $OPS_WORKDIR 或 /workspace/.ops-work）")
    parser.add_argument("--virtual-clock", action="store_true",
                        help="使用持久化虚拟时钟（重放/演练用，可用 clock advance 推进）")
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="初始化工作目录与测试服务 test-svc")
    p_init.set_defaults(func=cmd_init)

    p_clock = sub.add_parser("clock", help="时钟查看/推进（配合 --virtual-clock）")
    csub = p_clock.add_subparsers(dest="clock_cmd", required=True)
    c_init = csub.add_parser("init", help="把虚拟时钟设为指定时间")
    c_init.add_argument("--at", required=True)
    c_init.set_defaults(func=cmd_clock)
    c_show = csub.add_parser("show", help="显示当前时钟")
    c_show.set_defaults(func=cmd_clock)
    c_adv = csub.add_parser("advance", help="推进虚拟时钟（秒）")
    c_adv.add_argument("seconds", type=int)
    c_adv.set_defaults(func=cmd_clock)
    c_set = csub.add_parser("set", help="设置虚拟时钟到 ISO 时间")
    c_set.add_argument("--at", required=True)
    c_set.set_defaults(func=cmd_clock)

    p_new = sub.add_parser("new", help="创建变更单")
    nsub = p_new.add_subparsers(dest="new_cmd", required=True)
    n_normal = nsub.add_parser("normal", help="创建普通变更（需两段确认）")
    n_normal.add_argument("--id", required=True)
    n_normal.add_argument("--title", required=True)
    n_normal.add_argument("--set", dest="sets", action="append", default=[],
                          help="key=value，可重复；值按 int/float/bool/string 解析")
    n_normal.add_argument("--by", required=True)
    n_normal.add_argument("--reason", default="")
    n_normal.set_defaults(func=cmd_new_normal)

    p_em = sub.add_parser("emergency", help="紧急变更（限时、限范围、破窗执行）")
    esub = p_em.add_subparsers(dest="em_cmd", required=True)
    e_create = esub.add_parser("create", help="创建紧急变更单并开启窗口")
    e_create.add_argument("--id", required=True)
    e_create.add_argument("--title", required=True)
    e_create.add_argument("--set", dest="sets", action="append", default=[])
    e_create.add_argument("--ttl", type=int, required=True, help="窗口时长（秒）")
    e_create.add_argument("--scope-keys", action="append", default=[],
                          help="允许触碰的键，可重复；默认等于 --set 的键")
    e_create.add_argument("--by", required=True)
    e_create.add_argument("--reason", default="")
    e_create.set_defaults(func=cmd_emergency_create)
    e_exec = esub.add_parser("exec", help="破窗执行紧急变更（必须在窗口与范围内）")
    e_exec.add_argument("id")
    e_exec.add_argument("--break-glass", action="store_true", help="显式破窗确认")
    e_exec.add_argument("--fault", choices=["lose-receipt"], default=None)
    e_exec.add_argument("--by", default="oncall")
    e_exec.set_defaults(func=cmd_emergency_exec)

    p_app = sub.add_parser("approve", help="普通变更第一段确认：审批批准")
    p_app.add_argument("id")
    p_app.add_argument("--by", required=True)
    p_app.add_argument("--note", default="")
    p_app.set_defaults(func=cmd_approve)

    p_conf = sub.add_parser("confirm", help="普通变更第二段确认：执行授权")
    p_conf.add_argument("id")
    p_conf.add_argument("--by", required=True)
    p_conf.add_argument("--note", default="")
    p_conf.set_defaults(func=cmd_confirm)

    p_rebase = sub.add_parser("rebase", help="冲突后以生效状态重整计划（修订后需重新两段确认）")
    p_rebase.add_argument("id")
    p_rebase.add_argument("--drop-key", action="append", default=[], help="从计划中剔除的键")
    p_rebase.add_argument("--by", required=True)
    p_rebase.add_argument("--note", default="")
    p_rebase.set_defaults(func=cmd_rebase)

    p_exec = sub.add_parser("exec", help="执行变更（执行前做生效状态冲突查找）")
    p_exec.add_argument("id")
    p_exec.add_argument("--fault", choices=["lose-receipt"], default=None,
                         help="故障注入：执行回执丢失（命令仍真实执行）")
    p_exec.add_argument("--break-glass", action="store_true", help="紧急变更破窗确认")
    p_exec.add_argument("--by", default="operator")
    p_exec.set_defaults(func=cmd_exec)

    p_ver = sub.add_parser("verify", help="验证已生效状态；回执丢失时据此对账重建")
    p_ver.add_argument("id")
    p_ver.set_defaults(func=cmd_verify)

    p_arc = sub.add_parser("archive", help="把已验证的紧急修复事后归档为受保护基线")
    p_arc.add_argument("id")
    p_arc.add_argument("--by", default="archive-bot")
    p_arc.set_defaults(func=cmd_archive)

    p_rb = sub.add_parser("rollback", help="回滚普通变更（默认 scoped 键级；快照模式受归档守卫）")
    p_rb.add_argument("id")
    p_rb.add_argument("--mode", choices=[C.ROLLBACK_SCOPED, C.ROLLBACK_BASELINE_SNAPSHOT,
                                          C.ROLLBACK_PRE_APPLY_SNAPSHOT],
                      default=C.ROLLBACK_SCOPED)
    p_rb.add_argument("--by", default="operator")
    p_rb.add_argument("--reason", default="")
    p_rb.set_defaults(func=cmd_rollback)

    p_prov = sub.add_parser("provenance", help="输出每个配置键的最终来源与证据")
    p_prov.set_defaults(func=cmd_provenance)

    p_eff = sub.add_parser("effective", help="查看 test-svc 当前已生效配置（真实命令）")
    p_eff.add_argument("--key", default=None)
    p_eff.set_defaults(func=cmd_effective)

    p_status = sub.add_parser("status", help="控制台仪表盘")
    p_status.set_defaults(func=cmd_status)

    p_list = sub.add_parser("list", help="列出所有变更单/回滚单")
    p_list.set_defaults(func=cmd_list)

    p_audit = sub.add_parser("audit", help="查看事件审计流")
    p_audit.add_argument("--cr", default=None)
    p_audit.add_argument("--limit", type=int, default=40)
    p_audit.set_defaults(func=cmd_audit)

    p_cmd = sub.add_parser("commands", help="查看实际执行过的命令台账")
    p_cmd.add_argument("--limit", type=int, default=60)
    p_cmd.set_defaults(func=cmd_commands)

    p_conflicts = sub.add_parser("conflicts", help="列出冲突/拦截报告")
    p_conflicts.set_defaults(func=cmd_conflicts)

    p_archs = sub.add_parser("archives", help="列出事后归档记录")
    p_archs.set_defaults(func=cmd_archives)

    p_shell = sub.add_parser("shell", help="交互式终端（输入子命令，如 status / list）")
    p_shell.set_defaults(func=cmd_shell)

    p_replay = sub.add_parser("replay", help="确定性重放：审批延迟→回执丢失→窗口结束")
    p_replay.add_argument("--dir", default=str(REPLAY_WORKDIR), help="重放工作目录（每次重置）")
    p_replay.add_argument("--keep", action="store_true", help="保留重放目录（默认重置重建）")
    p_replay.set_defaults(func=cmd_replay)

    return parser


# ---------------------------------------------------------------------------
# 命令处理
# ---------------------------------------------------------------------------

def cmd_init(args, ctx: Context) -> int:
    rec = workflow.init_lab(ctx)
    ctx.out.ok(f"测试服务 {C.DEFAULT_SERVICE} 已初始化：{rec.get('config_path')}")
    ctx.out.kv("基线版本", f"v{rec.get('config_version')}")
    ctx.out.kv("基线配置", rec.get("keys"))
    return C.EXIT_OK


def cmd_clock(args, ctx: Context) -> int:
    if ctx.clock.mode != "virtual":
        raise OpsError(C.EXIT_GATE_DENIED,
                       "clock 控制需要虚拟时钟：请在全局加 --virtual-clock（或设置 OPS_VIRTUAL_CLOCK=1）")
    if args.clock_cmd == "show":
        ctx.out.kv("时钟模式", ctx.clock.mode)
        ctx.out.kv("当前时间", ctx.clock.iso())
        ctx.out.kv("epoch", ctx.clock.epoch())
    elif args.clock_cmd == "init" or args.clock_cmd == "set":
        when = ctx.clock.set_to(args.at)
        ctx.out.ok(f"虚拟时钟已设置为 {when}")
    elif args.clock_cmd == "advance":
        when = ctx.clock.advance(args.seconds)
        ctx.out.ok(f"虚拟时钟推进 +{args.seconds}s → {when}")
    return C.EXIT_OK


def cmd_new_normal(args, ctx: Context) -> int:
    sets = _set_pair(args.sets)
    if not sets:
        raise OpsError(C.EXIT_GATE_DENIED, "至少需要一个 --set key=value")
    cr = workflow.create_normal(ctx, cid=args.id, title=args.title, sets=sets,
                                by=args.by, reason=args.reason)
    ctx.out.ok(f"普通变更单 {args.id} 已创建（状态 {cr['status']}，rev{cr['revision']}）")
    ctx.out.table(["键", "建单时生效值", "计划目标值"],
                  [[t["key"], t["from"], t["to"]] for t in cr["targets"]])
    ctx.out.info(f"建单基线快照: {cr['baseline_snapshot']['path']}")
    ctx.out.section("两段确认流程")
    ctx.out.emit(f"  第 1 段（审批）: opsctl approve {args.id} --by <审批人>")
    ctx.out.emit(f"  第 2 段（执行确认）: opsctl confirm {args.id} --by <操作人>")
    ctx.out.emit(f"  执行: opsctl exec {args.id}   验证: opsctl verify {args.id}")
    return C.EXIT_OK


def cmd_emergency_create(args, ctx: Context) -> int:
    sets = _set_pair(args.sets)
    if not sets:
        raise OpsError(C.EXIT_GATE_DENIED, "至少需要一个 --set key=value")
    cr = workflow.create_emergency(ctx, cid=args.id, title=args.title, sets=sets,
                                    ttl_seconds=args.ttl, scope_keys=args.scope_keys or None,
                                    by=args.by, reason=args.reason)
    ctx.out.ok(f"紧急变更单 {args.id} 已创建（状态 {cr['status']}）")
    ctx.out.kv("变更补丁", cr["plan_patch"])
    ctx.out.kv("允许范围(键)", cr["scope"]["keys"])
    ctx.out.kv("窗口", f"{cr['window']['opened_at']}  →  {cr['window']['closes_at']}（{args.ttl}s）")
    ctx.out.emit(f"  破窗执行（窗口内）: opsctl emergency exec {args.id} --break-glass --by {args.by}")
    return C.EXIT_OK


def cmd_emergency_exec(args, ctx: Context) -> int:
    res = workflow.execute(ctx, args.id, fault=args.fault, break_glass=args.break_glass, by=args.by)
    r = res["receipt"]
    ctx.out.ok(f"紧急变更 {args.id} 已执行并生效：effect #{r['seq']} → config v{r['version']}")
    ctx.out.kv("补丁", r["patch"])
    ctx.out.kv("生效后", r["after"])
    ctx.out.emit(f"  下一步: opsctl verify {args.id} && opsctl archive {args.id}")
    return C.EXIT_OK


def cmd_approve(args, ctx: Context) -> int:
    cr = workflow.approve(ctx, args.id, args.by, args.note)
    ctx.out.ok(f"{args.id} 第一段确认完成（审批人 {args.by}，rev{cr['revision']}）→ 状态 {cr['status']}")
    ctx.out.emit(f"  等待第二段执行确认: opsctl confirm {args.id} --by <操作人>")
    return C.EXIT_OK


def cmd_confirm(args, ctx: Context) -> int:
    cr = workflow.confirm_execution(ctx, args.id, args.by, args.note)
    ctx.out.ok(f"{args.id} 第二段确认完成（操作人 {args.by}）→ 状态 {cr['status']}，可以执行")
    ctx.out.emit(f"  执行: opsctl exec {args.id}")
    return C.EXIT_OK


def cmd_rebase(args, ctx: Context) -> int:
    cr = workflow.rebase(ctx, args.id, args.drop_key, args.by, args.note)
    ctx.out.ok(f"{args.id} 已重整为 rev{cr['revision']}，两段确认已重置")
    if cr.get("rebase", {}).get("dropped"):
        ctx.out.table(["剔除键", "原计划目标", "当前生效值", "当前来源/归档"],
                      [[d["key"], d["original_to"], d["effective_value"],
                        f"{d['effective_source']}" + (f" / {d['archive_id']}" if d["archive_id"] else "")]
                       for d in cr["rebase"]["dropped"]])
    ctx.out.table(["保留目标键", "重整后基线(生效值)", "目标值"],
                  [[t["key"], t["from"], t["to"]] for t in cr["targets"]])
    ctx.out.emit(f"  请重新完成两段确认: opsctl approve {args.id} && opsctl confirm {args.id}")
    return C.EXIT_OK


def cmd_exec(args, ctx: Context) -> int:
    res = workflow.execute(ctx, args.id, fault=args.fault,
                           break_glass=args.break_glass, by=args.by)
    r = res["receipt"]
    ctx.out.ok(f"{args.id} 执行成功：实际命令已完成，effect #{r['seq']} → config v{r['version']}")
    ctx.out.kv("补丁", r["patch"])
    ctx.out.kv("变更后生效值", r["after"])
    ctx.out.emit(f"  请验证: opsctl verify {args.id}")
    return C.EXIT_OK


def cmd_verify(args, ctx: Context) -> int:
    res = workflow.verify(ctx, args.id)
    e = res["evidence"]
    if res["reconciled"]:
        ctx.out.title(f"回执对账：{args.id} 丢失的执行回执已依据已生效状态重建")
        ctx.out.ok(f"效果台账 #{e['seq']}（config v{e['version']}）证明命令确已生效，未重复执行")
        ctx.out.kv("对账依据", "config.json 当前值 + effects.jsonl")
        ctx.out.kv("执行前", e.get("before"))
        ctx.out.kv("执行后", e.get("after"))
        ctx.out.kv("重建回执", res["cr"]["verification"]["reconstructed_receipt"])
    else:
        ctx.out.ok(f"{args.id} 验证通过：当前生效配置与预期一致（effect #{e['seq']}, v{e['version']}）")
        ctx.out.kv("执行前 → 执行后", f"{e.get('before')}  →  {e.get('after')}")
    ctx.out.kv("单据状态", res["cr"]["status"])
    return C.EXIT_OK


def cmd_archive(args, ctx: Context) -> int:
    rec = workflow.archive_emergency(ctx, args.id, args.by)
    ctx.out.ok(f"紧急修复 {args.id} 已事后归档为 {rec['archive_id']}（不可变受保护基线）")
    ctx.out.kv("保护键", rec["protected_keys"])
    ctx.out.kv("归档补丁", rec["applied_patch"])
    ctx.out.kv("窗口结束", rec["window"]["closes_at"])
    ctx.out.kv("后快照", f"{rec['post_snapshot']}")
    ctx.out.kv("sha256", rec["post_sha256"])
    ctx.out.info("此后任何回滚若会把保护键改回旧值，将被归档守卫阻止。")
    return C.EXIT_OK


def cmd_rollback(args, ctx: Context) -> int:
    rb = workflow.rollback(ctx, args.id, mode=args.mode, by=args.by, reason=args.reason)
    ctx.out.ok(f"回滚单 {rb['id']}（{rb['mode']}）已执行并验证 → {rb['status']}")
    if rb.get("plan_patch"):
        ctx.out.kv("逆向补丁", rb["plan_patch"])
    if rb.get("result", {}).get("receipt"):
        r = rb["result"]["receipt"]
        ctx.out.kv("效果台账", f"#{r['seq']} → config v{r['version']}")
    parent = ctx.store.load_change(args.id)
    ctx.out.ok(f"原变更单 {args.id} 状态 → {parent['status']}（由 {parent.get('rolled_back_by')} 回滚）")
    return C.EXIT_OK


def cmd_provenance(args, ctx: Context) -> int:
    rep = workflow.build_provenance(ctx)
    ctx.out.title(f"最终配置来源 · {rep['service']} · config v{rep['config_version']}")
    ctx.out.table(["配置键", "最终值", "来源", "证据"],
                  [[r["key"], r["value"], r["source"], r["evidence"]] for r in rep["keys"]],
                  max_cell=96)
    if rep["archives"]:
        ctx.out.section("事后归档保护")
        for a in rep["archives"]:
            ctx.out.ok(f"{a['archive_id']} ← 紧急单 {a['source_cr']}；保护键 {a['protected_keys']}；"
                       f"指纹 {a['post_sha256'][:16]}…")
    if rep["expired_emergency"]:
        ctx.out.section("窗口结束未生效的紧急变更")
        for e in rep["expired_emergency"]:
            ctx.out.warn(f"{e['id']}《{e['title']}》窗口已于 {e['window_closes_at']} 结束，状态 {e['status']}，未写入配置")
    if rep["blocked_rollbacks"]:
        ctx.out.section("被守卫拦截的回滚")
        for b in rep["blocked_rollbacks"]:
            ctx.out.error(f"{b['id']}（回滚 {b['rollback_of']}，{b['mode']}）被阻止；"
                          f"涉事保护键 {b['blocked_keys']}")
    ctx.out.info(f"完整溯源报告已写入 {ctx.workdir / 'state' / 'provenance.json'}")
    return C.EXIT_OK


def cmd_effective(args, ctx: Context) -> int:
    cfg = ctx.svc.show()
    if args.key:
        ctx.out.emit(str(cfg["keys"].get(args.key)))
    else:
        ctx.out.json_block(cfg)
    return C.EXIT_OK


def cmd_status(args, ctx: Context) -> int:
    d = workflow.dashboard(ctx)
    ctx.out.title(f"opsctl 控制台 · {C.DEFAULT_SERVICE}")
    ctx.out.kv("工作目录", d["workdir"])
    ctx.out.kv("时钟", f"{d['clock']['mode']} · {d['clock']['now']}")
    if d["effective"]:
        eff = d["effective"]
        ctx.out.section("已生效配置")
        ctx.out.kv("config_version", f"v{eff.get('config_version')}（last_source={eff.get('last_source')}）")
        ctx.out.table(["键", "值"], [[k, v] for k, v in eff.get("keys", {}).items()])
    else:
        ctx.out.warn("测试服务尚未初始化：运行 `opsctl init` 或 `./replay.sh`")
    ctx.out.section(f"变更单（{len(d['changes'])}）")
    ctx.out.table(["ID", "类型", "状态", "标题", "创建时间"],
                  [[c["id"], c["kind"], c["status"], c["title"], c["created_at"]] for c in d["changes"]])
    ctx.out.section(f"归档（{len(d['archives'])}）· 冲突报告（{d['conflict_reports']}）")
    for a in d["archives"]:
        ctx.out.ok(f"{a['archive_id']} ← {a['source_cr']} 保护 {a['protected_keys']}")
    return C.EXIT_OK


def cmd_list(args, ctx: Context) -> int:
    items = ctx.store.list_changes()
    ctx.out.table(["ID", "类型", "状态", "回滚目标", "标题"],
                  [[c["id"], c.get("kind"), c.get("status"), c.get("rollback_of", ""), c.get("title", "")]
                   for c in items])
    return C.EXIT_OK


def cmd_audit(args, ctx: Context) -> int:
    events = ctx.store.events(args.cr)
    for e in events[-args.limit:]:
        detail = e.get("detail") or {}
        extra = ""
        if "types" in detail:
            extra = " " + ",".join(detail["types"])
        elif "patch" in detail:
            extra = " " + str(detail["patch"])
        elif "reason" in detail:
            extra = " " + str(detail["reason"])
        ctx.out.emit(f"  #{e['seq']:03d} {e['ts']}  {e['type']:<28} {e.get('cr_id') or '':<10} "
                     f"{e.get('actor') or '':<12}{extra}")
    return C.EXIT_OK


def cmd_commands(args, ctx: Context) -> int:
    records = ctx.store.commands()
    dispatched = [r for r in records if r.get("phase") == "dispatched"]
    done = {r["cmd_id"]: r for r in records if r.get("phase") in ("done", "receipt_lost")}
    rows = []
    for r in dispatched[-args.limit:]:
        fin = done.get(r["cmd_id"], {})
        status = "LOST" if fin.get("phase") == "receipt_lost" else f"rc={fin.get('rc')}"
        shell = r["shell"]
        if len(shell) > 96:
            shell = shell[:93] + "..."
        rows.append([r["cmd_id"], r["ts"][11:19], status, r.get("purpose", "")[:22], shell])
    ctx.out.table(["CMD", "时间", "结果", "用途", "实际命令"], rows)
    return C.EXIT_OK


def cmd_conflicts(args, ctx: Context) -> int:
    reports = ctx.store.list_conflict_reports()
    if not reports:
        ctx.out.ok("暂无冲突/拦截报告")
        return C.EXIT_OK
    for r in reports:
        kinds = [c.get("type") for c in r.get("conflicts", [])] or [r.get("reason")]
        cid = r.get("cr_id") or r.get("rb_id") or "?"
        stage = r.get("stage") or r.get("reason") or "-"
        ctx.out.emit(f"  · {r.get('at') or r.get('now') or '-'}  {cid:<10}  stage={stage}  kinds={kinds}")
        ctx.out.info(r.get("report_path", ""))
    return C.EXIT_OK


def cmd_archives(args, ctx: Context) -> int:
    arcs = ctx.store.list_archives()
    if not arcs:
        ctx.out.warn("暂无归档；紧急修复 verify 后执行 `opsctl archive <E-ID>`")
        return C.EXIT_OK
    ctx.out.table(["归档ID", "紧急单", "保护键", "归档时间", "记录路径"],
                  [[a["archive_id"], a["source_cr"], ",".join(a["protected_keys"]),
                    a["archived_at"], a["path"]] for a in arcs])
    return C.EXIT_OK


def cmd_shell(args, ctx: Context) -> int:
    parser = build_parser()
    ctx.out.title("opsctl 交互终端（输入 help 查看命令，exit 退出）")
    for line in _stdin_lines():
        line = line.strip()
        if not line:
            continue
        if line in ("exit", "quit", "q"):
            break
        if line in ("help", "?"):
            parser.print_help()
            continue
        try:
            ns = parser.parse_args(shlex.split(line))
            if hasattr(ns, "func") and ns.func is not cmd_replay:
                ns.func(ns, ctx)
            else:
                ctx.out.warn("请在系统命令行运行 `opsctl replay`")
        except SystemExit:
            pass
        except OpsError as exc:
            ctx.out.ops_error(exc)
        except Exception as exc:  # REPL 内不中断
            ctx.out.error(f"内部错误: {type(exc).__name__}: {exc}")
    return C.EXIT_OK


def _stdin_lines():
    if sys.stdin.isatty():
        while True:
            try:
                yield input("opsctl> ")
            except (EOFError, KeyboardInterrupt):
                yield "exit"
                return
    else:
        for line in sys.stdin:
            yield line


def cmd_replay(args, ctx: Context | None) -> int:
    from .replay import run_replay
    summary = run_replay(Path(args.dir) if hasattr(args, "dir") else REPLAY_WORKDIR,
                         reset=not args.keep)
    return C.EXIT_OK if summary.get("ok") else C.EXIT_FAILED


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------

def _default_workdir() -> str:
    import os
    return os.environ.get("OPS_WORKDIR") or str(REPO_ROOT / C.DEFAULT_WORKDIR_NAME)


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    workdir = args.workdir or _default_workdir()

    if args.command == "replay":
        return cmd_replay(args, None)

    virtual = bool(args.virtual_clock) or _env_true("OPS_VIRTUAL_CLOCK")
    ctx = Context.build(workdir, virtual=virtual)
    try:
        return args.func(args, ctx)
    except OpsError as exc:
        ctx.out.ops_error(exc)
        return exc.code
    except KeyError as exc:
        ctx.out.error(f"未找到变更单: {exc.args[0]}（用 `opsctl list` 查看现有单据）")
        return C.EXIT_NOT_FOUND
    except FileNotFoundError as exc:
        ctx.out.error(f"文件不存在: {exc}")
        return C.EXIT_NOT_FOUND
    except Exception as exc:  # noqa: BLE001 - 终端工具需要把异常渲染出来而不是栈追踪
        ctx.out.error(f"内部错误 {type(exc).__name__}: {exc}")
        return C.EXIT_FAILED


def _env_true(name: str) -> bool:
    import os
    return os.environ.get(name, "").lower() in ("1", "true", "yes", "on")
