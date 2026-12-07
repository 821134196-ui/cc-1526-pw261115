# -*- coding: utf-8 -*-
"""状态机、退出码与领域常量。"""

# 进程退出码：便于脚本与重放按结果分支
EXIT_OK = 0
EXIT_FAILED = 1          # 通用执行失败
EXIT_GATE_DENIED = 2     # 状态机/两段确认等门禁未满足
EXIT_CONFLICT = 3        # 基于已生效状态发现冲突，变更被阻止
EXIT_VERIFY_FAILED = 4   # 执行后验证不通过
EXIT_EMERGENCY_DENIED = 5  # 紧急变更超出时长窗口或范围
EXIT_ARCHIVE_BLOCKED = 6   # 回滚会覆盖已归档的紧急修复
EXIT_RECEIPT_UNKNOWN = 7   # 命令已执行但执行回执丢失，需 verify 对账
EXIT_NOT_FOUND = 10

# 普通变更状态
DRAFT = "DRAFT"                    # 已建单，等待第一段确认（审批）
APPROVED = "APPROVED"              # 第一段确认完成，等待第二段（执行确认）
CONFIRMED = "CONFIRMED"            # 两段确认齐备，可执行
CONFLICT = "CONFLICT"              # 执行前基于生效状态发现冲突
RECEIPT_UNKNOWN = "RECEIPT_UNKNOWN"  # 已派发执行但回执丢失
APPLIED = "APPLIED"                # 执行成功，待验证
VERIFIED = "VERIFIED"              # 验证通过
ROLLED_BACK = "ROLLED_BACK"        # 已被（合规的）回滚复原

# 紧急变更状态
EM_ARMED = "EM_ARMED"              # 已建单且在窗口内，待 break-glass 执行
EM_APPLIED = "EM_APPLIED"
EM_VERIFIED = "EM_VERIFIED"
EM_ARCHIVED = "EM_ARCHIVED"        # 已事后归档（受保护）
EM_EXPIRED = "EM_EXPIRED"          # 窗口结束仍未执行

# 回滚单状态
RB_PLANNED = "RB_PLANNED"
RB_BLOCKED = "RB_BLOCKED"
RB_EXECUTED = "RB_EXECUTED"
RB_VERIFIED = "RB_VERIFIED"

KIND_NORMAL = "normal"
KIND_EMERGENCY = "emergency"
KIND_ROLLBACK = "rollback"

# 冲突/拦截类型
C_KEY_DRIFT = "KEY_DRIFT"                       # 计划基线与当前生效值不一致
C_ARCHIVE_PROTECTED_KEY = "ARCHIVE_PROTECTED_KEY"      # 前向变更会改动归档保护键
C_ARCHIVE_PROTECTED_REVERT = "ARCHIVE_PROTECTED_REVERT"  # 回滚快照会把紧急修复改回旧值
C_ROLLBACK_BASE_DRIFT = "ROLLBACK_BASE_DRIFT"  # 回滚目标键在变更生效后又被改动
C_SCOPE_VIOLATION = "SCOPE_VIOLATION"
C_WINDOW_EXPIRED = "EMERGENCY_WINDOW_EXPIRED"

ROLLBACK_BASELINE_SNAPSHOT = "baseline-snapshot"  # 恢复建单时的整份基线快照（高危）
ROLLBACK_SCOPED = "scoped"                          # 只逆向本单实际改动的键（默认、安全）
ROLLBACK_PRE_APPLY_SNAPSHOT = "pre-apply-snapshot"  # 恢复本次执行前的新鲜快照

DEFAULT_SERVICE = "test-svc"
DEFAULT_WORKDIR_NAME = ".ops-work"

# 重放使用的固定虚拟时钟起点：2026-12-08 09:00:00 +08:00
REPLAY_T0_ISO = "2026-12-08T09:00:00+08:00"
