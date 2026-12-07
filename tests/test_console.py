# -*- coding: utf-8 -*-
"""核心工作流测试：两段确认、紧急门禁、生效状态冲突、回执对账、归档守卫、溯源。"""
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from opsconsole import constants as C
from opsconsole.context import Context
from opsconsole.errors import OpsError
from opsconsole.render import Reporter
from opsconsole import workflow
from opsconsole.replay import run_replay, MAIN_PY


class WorkflowTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ops-test-"))
        self.buf = io.StringIO()
        self.ctx = Context.build(self.tmp, virtual=True, out=Reporter(stream=self.buf))
        self.ctx.clock.set_to("2026-12-08T09:00:00+08:00")
        workflow.init_lab(self.ctx)

    def config_keys(self):
        return json.loads((self.tmp / "lab" / "test-svc" / "config.json").read_text())["keys"]

    def expect_ops_error(self, code, fn, *args, **kwargs):
        with self.assertRaises(OpsError) as cm:
            fn(*args, **kwargs)
        self.assertEqual(cm.exception.code, code, msg=str(cm.exception))
        return cm.exception

    # ---- 普通变更两段确认 -------------------------------------------------
    def test_normal_requires_two_confirmations(self):
        workflow.create_normal(self.ctx, cid="N1", title="t",
                              sets={"timeout_ms": 2500}, by="alice")
        # 未审批 → 不能执行
        self.expect_ops_error(C.EXIT_GATE_DENIED, workflow.execute, self.ctx, "N1")
        workflow.approve(self.ctx, "N1", "bob")
        # 只有第一段 → 仍不能执行
        self.expect_ops_error(C.EXIT_GATE_DENIED, workflow.execute, self.ctx, "N1")
        workflow.confirm_execution(self.ctx, "N1", "carol")
        res = workflow.execute(self.ctx, "N1")
        self.assertEqual(res["receipt"]["after"]["timeout_ms"], 2500)
        v = workflow.verify(self.ctx, "N1")
        self.assertFalse(v["reconciled"])
        self.assertEqual(self.ctx.store.load_change("N1")["status"], C.VERIFIED)
        self.assertEqual(self.config_keys()["timeout_ms"], 2500)

    def test_confirm_requires_approval_and_revision(self):
        workflow.create_normal(self.ctx, cid="N1", title="t",
                              sets={"timeout_ms": 2500}, by="alice")
        self.expect_ops_error(C.EXIT_GATE_DENIED, workflow.confirm_execution,
                              self.ctx, "N1", "carol")
        workflow.approve(self.ctx, "N1", "bob")
        # rebase 会使审批针对旧修订而失效：先把单据置于可 rebase 的冲突态
        cr = self.ctx.store.load_change("N1")
        cr["status"] = C.CONFLICT
        self.ctx.store.save_change(cr)
        # 直接构造一个需要 rebase 的场景：先让生效值漂移
        workflow.create_emergency(self.ctx, cid="E0", title="e",
                                  sets={"rate_limit_qps": 400}, ttl_seconds=300,
                                  scope_keys=["rate_limit_qps"], by="dave")
        workflow.execute(self.ctx, "E0", break_glass=True, by="dave")
        workflow.verify(self.ctx, "E0")
        workflow.rebase(self.ctx, "N1", drop_keys=[], by="carol",
                        note="timeout 键基线未漂移；这里仅验证修订重置")
        # rebase 未改目标但 revision 仍 +1，旧审批失效
        self.expect_ops_error(C.EXIT_GATE_DENIED, workflow.confirm_execution,
                              self.ctx, "N1", "carol")

    # ---- 紧急变更窗口与范围 ----------------------------------------------
    def test_emergency_window_scope_and_break_glass(self):
        workflow.create_emergency(self.ctx, cid="E1", title="hotfix",
                                  sets={"rate_limit_qps": 400}, ttl_seconds=60,
                                  scope_keys=["rate_limit_qps"], by="dave")
        # 没有 --break-glass
        self.expect_ops_error(C.EXIT_EMERGENCY_DENIED, workflow.execute,
                              self.ctx, "E1")
        # 窗口内正常执行
        workflow.execute(self.ctx, "E1", break_glass=True, by="dave")
        workflow.verify(self.ctx, "E1")
        rec = workflow.archive_emergency(self.ctx, "E1", by="bot")
        self.assertEqual(rec["protected_keys"], ["rate_limit_qps"])
        self.assertEqual(self.config_keys()["rate_limit_qps"], 400)

        # 超范围：计划改 max_replicas，但 scope 只允许 rate_limit_qps
        workflow.create_emergency(self.ctx, cid="E3", title="scope-violation",
                                  sets={"max_replicas": 6}, ttl_seconds=300,
                                  scope_keys=["rate_limit_qps"], by="dave")
        self.expect_ops_error(C.EXIT_EMERGENCY_DENIED, workflow.execute,
                              self.ctx, "E3", break_glass=True)
        self.assertEqual(self.config_keys()["max_replicas"], 3)

        # 窗口结束：E2 建单后时钟越过截止，执行被拒且不写配置
        workflow.create_emergency(self.ctx, cid="E2", title="late",
                                  sets={"max_replicas": 6}, ttl_seconds=10,
                                  scope_keys=["max_replicas"], by="dave")
        self.ctx.clock.advance(20)
        self.expect_ops_error(C.EXIT_EMERGENCY_DENIED, workflow.execute,
                              self.ctx, "E2", break_glass=True)
        e2 = self.ctx.store.load_change("E2")
        self.assertEqual(e2["status"], C.EM_EXPIRED)
        self.assertEqual(self.config_keys()["max_replicas"], 3)
        # 被拒的恢复/变更命令不应出现在命令台账
        shells = [r.get("shell", "") for r in self.ctx.store.commands()
                  if r.get("phase") == "dispatched"]
        self.assertFalse(any(" E2" in s and "patch" in s for s in shells))

    # ---- 基于已生效状态的冲突查找 -----------------------------------------
    def test_effective_state_conflict_blocks_stale_plan(self):
        # N1 基于 v1 基线计划把 rate_limit 100→150（还带一个 timeout 键）
        workflow.create_normal(self.ctx, cid="N1", title="stale",
                              sets={"timeout_ms": 2500, "rate_limit_qps": 150}, by="alice")
        workflow.approve(self.ctx, "N1", "bob")
        workflow.confirm_execution(self.ctx, "N1", "carol")

        # 等待期间紧急单 E1 把同一键改成 400 并归档
        workflow.create_emergency(self.ctx, cid="E1", title="emergency",
                                  sets={"rate_limit_qps": 400}, ttl_seconds=300,
                                  scope_keys=["rate_limit_qps"], by="dave")
        workflow.execute(self.ctx, "E1", break_glass=True, by="dave")
        workflow.verify(self.ctx, "E1")
        workflow.archive_emergency(self.ctx, "E1")

        exc = self.expect_ops_error(C.EXIT_CONFLICT, workflow.execute, self.ctx, "N1")
        kinds = {c["type"] for c in exc.report["conflicts"]}
        self.assertIn(C.C_KEY_DRIFT, kinds)
        drift = next(c for c in exc.report["conflicts"] if c["type"] == C.C_KEY_DRIFT)
        self.assertEqual(drift["planned_base"], 100)
        self.assertEqual(drift["current_effective"], 400)
        self.assertEqual(drift["effective_source"], "E1")
        self.assertEqual(drift["archive_id"], "ARC-E1")
        # 冲突阻止后配置未被 N1 改动
        self.assertEqual(self.config_keys()["rate_limit_qps"], 400)
        self.assertEqual(self.config_keys()["timeout_ms"], 1000)
        self.assertEqual(self.ctx.store.load_change("N1")["status"], C.CONFLICT)

        # rebase 剔除被占用键 → 重新两段确认 → 只改 timeout，成功
        workflow.rebase(self.ctx, "N1", drop_keys=["rate_limit_qps"], by="carol", note="resolve")
        self.assertEqual(self.ctx.store.load_change("N1")["revision"], 2)
        workflow.approve(self.ctx, "N1", "bob")
        workflow.confirm_execution(self.ctx, "N1", "carol")
        workflow.execute(self.ctx, "N1")
        workflow.verify(self.ctx, "N1")
        self.assertEqual(self.config_keys()["timeout_ms"], 2500)
        self.assertEqual(self.config_keys()["rate_limit_qps"], 400)

    # ---- 执行回执丢失 → 验证对账，不重复执行 ------------------------------
    def test_receipt_loss_reconciled_from_effective_state(self):
        workflow.create_normal(self.ctx, cid="N1", title="lost-receipt",
                              sets={"timeout_ms": 2500}, by="alice")
        workflow.approve(self.ctx, "N1", "bob")
        workflow.confirm_execution(self.ctx, "N1", "carol")

        self.expect_ops_error(C.EXIT_RECEIPT_UNKNOWN, workflow.execute,
                              self.ctx, "N1", fault="lose-receipt")
        cr = self.ctx.store.load_change("N1")
        self.assertEqual(cr["status"], C.RECEIPT_UNKNOWN)
        # 命令确实真实生效
        self.assertEqual(self.config_keys()["timeout_ms"], 2500)
        effects_before = self.ctx.svc.effects(source="N1")
        self.assertEqual(len(effects_before), 1)

        # 未对账前禁止盲目重跑
        self.expect_ops_error(C.EXIT_GATE_DENIED, workflow.execute, self.ctx, "N1")

        v = workflow.verify(self.ctx, "N1")
        self.assertTrue(v["reconciled"])
        cr = self.ctx.store.load_change("N1")
        self.assertEqual(cr["status"], C.VERIFIED)
        self.assertTrue(cr["applied"]["reconstructed_from_lost_receipt"])
        self.assertTrue(Path(cr["verification"]["reconstructed_receipt"]).exists())
        # 对账没有产生第二条 N1 效果
        self.assertEqual(len(self.ctx.svc.effects(source="N1")), 1)
        self.assertIn("RECEIPT_RECONCILED", [e["type"] for e in self.ctx.store.events()])

    # ---- 归档守卫：阻止危险整份回滚，scoped 回滚保留紧急修复 --------------
    def test_archive_guard_blocks_baseline_rollback_allows_scoped(self):
        # N1 建单时基线 rate_limit=100，并带基线快照
        workflow.create_normal(self.ctx, cid="N1", title="normal-tune",
                              sets={"timeout_ms": 2500}, by="alice")
        workflow.approve(self.ctx, "N1", "bob")
        workflow.confirm_execution(self.ctx, "N1", "carol")
        workflow.execute(self.ctx, "N1")
        workflow.verify(self.ctx, "N1")

        # 延迟期间 E1 紧急改同一服务的 rate_limit 并归档
        self.ctx.clock.advance(120)
        workflow.create_emergency(self.ctx, cid="E1", title="hotfix",
                                  sets={"rate_limit_qps": 400}, ttl_seconds=90,
                                  scope_keys=["rate_limit_qps"], by="dave")
        workflow.execute(self.ctx, "E1", break_glass=True, by="dave")
        workflow.verify(self.ctx, "E1")
        workflow.archive_emergency(self.ctx, "E1")

        # 旧预案：用 N1 建单基线快照整份回滚 → 必须被归档守卫阻止
        exc = self.expect_ops_error(C.EXIT_ARCHIVE_BLOCKED, workflow.rollback,
                                    self.ctx, "N1", mode=C.ROLLBACK_BASELINE_SNAPSHOT,
                                    by="carol", reason="legacy runbook")
        block = exc.report["conflicts"][0]
        self.assertEqual(block["type"], C.C_ARCHIVE_PROTECTED_REVERT)
        self.assertEqual(block["snapshot_value"], 100)
        self.assertEqual(block["archived_value"], 400)
        rb1 = self.ctx.store.load_change("RB-N1-1")
        self.assertEqual(rb1["status"], C.RB_BLOCKED)
        # 配置原封不动
        keys = self.config_keys()
        self.assertEqual(keys["rate_limit_qps"], 400)
        self.assertEqual(keys["timeout_ms"], 2500)
        # 被阻止的 restore 命令从未派发
        shells = [r.get("shell", "") for r in self.ctx.store.commands()
                  if r.get("phase") == "dispatched"]
        self.assertFalse(any(" restore " in s for s in shells))

        # 合规 scoped 回滚：只回 timeout
        rb2 = workflow.rollback(self.ctx, "N1", mode=C.ROLLBACK_SCOPED,
                                by="carol", reason="narrow scope")
        self.assertEqual(rb2["status"], C.RB_VERIFIED)
        keys = self.config_keys()
        self.assertEqual(keys["timeout_ms"], 1000)
        self.assertEqual(keys["rate_limit_qps"], 400)  # 紧急修复完好
        self.assertEqual(self.ctx.store.load_change("N1")["status"], C.ROLLED_BACK)

        prov = workflow.build_provenance(self.ctx)
        src = {r["key"]: r["source_id"] for r in prov["keys"]}
        self.assertEqual(src["rate_limit_qps"], "E1")
        self.assertEqual(src["timeout_ms"], "RB-N1-2")
        self.assertEqual(src["max_replicas"], "BASELINE")

    # ---- 端到端重放（子进程驱动真实 CLI） ----------------------------------
    def test_full_replay_scenario_passes(self):
        summary = run_replay(Path(self.tmp) / "replay", reset=True, out=io.StringIO())
        self.assertTrue(summary["ok"], msg=json.dumps(summary["invariants"], ensure_ascii=False, indent=2))
        self.assertTrue(all(s["ok"] for s in summary["steps"]))


class CliSubprocessTests(unittest.TestCase):
    def test_help_and_shell_piped(self):
        import subprocess
        help_proc = subprocess.run([sys.executable, str(MAIN_PY), "--help"],
                                   capture_output=True, text=True, timeout=60)
        self.assertEqual(help_proc.returncode, 0)
        self.assertIn("replay", help_proc.stdout)

        wd = tempfile.mkdtemp(prefix="ops-shell-")
        shell_proc = subprocess.run(
            [sys.executable, str(MAIN_PY), "--workdir", wd, "shell"],
            input="status\nlist\nexit\n", capture_output=True, text=True, timeout=60)
        self.assertEqual(shell_proc.returncode, 0, msg=shell_proc.stderr)
        self.assertIn("opsctl", shell_proc.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)
