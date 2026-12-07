# opsconsole · 带批准 / 执行 / 验证的运维控制台

一个零第三方依赖（Python 3.11 标准库）的终端运维工具，内置一个**真实操作磁盘配置**的测试服务
`test-svc`，并提供一条确定性故障重放脚本，完整演绎：

> **普通变更两段确认 → 审批延迟期间紧急修复落地同一服务 → 生效状态冲突拦截陈旧计划 →
> 执行回执丢失后以生效状态对账 → 紧急窗口结束拒绝迟到执行 → 归档守卫阻止普通回滚覆盖紧急修复
> → 合规 scoped 回滚 → 输出每步实际命令与最终配置来源。**

## 快速开始

```bash
# 1) 一键重放完整场景（约 10 秒，全新目录 run/replay，可反复运行）
./replay.sh

# 2) 运行测试（8 个用例，含子进程端到端重放）
./run_tests.sh        # 或 make test

# 3) 直接使用终端工具（默认工作目录 ./.ops-work，真实时钟）
./opsctl init
./opsctl --help
./opsctl shell        # 交互式 REPL：status / list / approve ...
```

重放的完整文字记录（含每一步实际执行的命令）已生成在
[`docs/replay-transcript.txt`](docs/replay-transcript.txt)；机器可读结果在
`run/replay/state/replay-summary.json` 与 `run/replay/state/provenance.json`。

## 重放场景与时间线

重放使用固定虚拟时钟 `2026-12-08T09:00:00+08:00`，通过 `clock advance` 显式推进，
因此“紧急窗口结束”是确定性事件，不依赖真实等待。28 个步骤全部以**真实子进程**调用
`./opsctl`（即用户实际使用的工具），控制台再以子进程调用 `bin/testsvc` 操作真实
`config.json`。

| 步骤 | 节拍 | 关键命令（实际执行） | 结果 |
|---|---|---|---|
| 01–02 | 准备 | `opsctl clock init`；`testsvc init` | 基线 v1：`timeout_ms=1000, rate_limit_qps=100, max_replicas=3, circuit=closed` |
| 03–04 | 普通单 N1 | `new normal --set timeout_ms=2500 --set rate_limit_qps=150`；`approve N1`（第 1 段确认） | N1 rev1 `DRAFT→APPROVED`，建单基线快照 `snap-001-baseline-N1.json` |
| 05 | **① 审批延迟** | `clock advance 150` | 第 2 段确认滞留，时钟到 09:02:30 |
| 06–09 | 紧急 E1 | `emergency create E1 --set rate_limit_qps=400 --ttl 90 --scope-keys rate_limit_qps`；`emergency exec E1 --break-glass`；`verify E1`；`archive E1` | `testsvc patch`（effect #1，v2）限流 100→**400**；验证通过；事后归档 `ARC-E1`，保护键 `rate_limit_qps`，快照+sha256 固化 |
| 10–12 | 延迟确认到达 | `clock advance 50`；`confirm N1`（第 2 段）；`exec N1` | **基于已生效状态冲突查找**：`KEY_DRIFT rate_limit_qps 计划基线 100 / 当前 400 / 来源 E1 / 归档 ARC-E1` → 退出码 3，**未运行任何变更命令** |
| 13–16 | 冲突处置 | `rebase N1 --drop-key rate_limit_qps`；重新 `approve` + `confirm`（rev2） | 计划收敛为仅 `timeout_ms 1000→2500`，两段确认按修订重做 |
| 17 | 第二张紧急单 E2 | `clock advance 15`；`emergency create E2 --set max_replicas=6 --ttl 25 --scope-keys max_replicas` | 窗口 09:03:35→09:04:00 |
| 18–19 | **② 执行回执丢失** | `exec N1 --fault lose-receipt`；`verify N1` | `testsvc patch`（effect #2，v3）**真实落盘**但回执链路丢失（退出码 7，`RECEIPT_UNKNOWN`）；`verify` 读取 config + effects 台账对账，**不重跑**，重建回执 → `VERIFIED`，事件 `RECEIPT_RECONCILED` |
| 20–21 | **③ 紧急窗口结束** | `clock advance 30`（到 09:04:05）；`emergency exec E2 --break-glass` | 时钟已越过 09:04:00 截止 → 退出码 5 `EMERGENCY_WINDOW_EXPIRED`，E2 `EM_EXPIRED`，**执行命令未派发**，`max_replicas` 保持 3 |
| 22 | 态势核对 | `status` / `effective` | v3：`rate_limit_qps=400, timeout_ms=2500` |
| 23 | 危险回滚 | `rollback N1 --mode baseline-snapshot`（旧预案整份恢复建单快照） | 归档守卫发现快照内 `rate_limit_qps=100` 会把 ARC-E1 保留的 400 改回 → 退出码 6 `ARCHIVE_PROTECTED_REVERT`，报告给出**本会执行**的 `testsvc restore ... --source RB-N1-1`；命令**未执行**，配置不变 |
| 24 | 保护核验 | `effective` | `rate_limit_qps` 仍为 **400** |
| 25 | 合规回滚 | `rollback N1 --mode scoped`（RB-N1-2） | 守卫确认 `timeout_ms` 非保护键且基线未漂移 → `testsvc patch {"timeout_ms":1000}`（effect #3，v4）→ 验证 → N1 `ROLLED_BACK` |
| 26–28 | 溯源与审计 | `provenance`；`conflicts`；`commands` | 每个键的最终值与来源单号/效果证据；冲突报告与命令台账齐全 |

### 最终配置来源（重放终态）

| 配置键 | 最终值 | 来源 | 证据 |
|---|---|---|---|
| `rate_limit_qps` | **400** | 紧急变更 **E1** → 事后归档 **ARC-E1**（窗口已结束但修复受保护） | effects #1 → config v2 |
| `timeout_ms` | **1000** | 回滚单 **RB-N1-2**（scoped 回滚 N1 rev2） | effects #3 → config v4 |
| `max_replicas` | 3 | `BASELINE`（E2 窗口过期，从未生效） | init v1 |
| `circuit` | closed | `BASELINE` | init v1 |

重放结束时 `replay-summary.json` 中 23 条不变量全部为 `true`，包括三个故障事件的先后顺序
（`APPROVAL_CONFIRMED < RECEIPT_LOST < EM_WINDOW_EXPIRED < ROLLBACK_BLOCKED_BY_ARCHIVE`）
以及“被阻止的 restore 命令从未出现在命令台账中”。

## 核心机制

### 1. 普通变更的两段确认（按修订失效）

`DRAFT --approve--> APPROVED --confirm--> CONFIRMED --exec--> APPLIED --verify--> VERIFIED`

- 第 1 段 `approve` 是审批；第 2 段 `confirm` 是执行授权，二者都记录操作人、时间、备注与**修订号**。
- 计划经 `rebase` 修改后修订号 +1，两段确认自动作废，必须重新确认——防止“旧审批覆盖新计划”。
- 未齐备确认、或状态不对时 `exec` 直接拒绝（退出码 2），不触碰服务。

### 2. 紧急变更：有限时长 + 有限范围 + 破窗留痕

- 创建时写入 `window = {opened_at, closes_at, ttl_seconds}` 与 `scope.keys`；
- 执行必须带 `--break-glass` 并记录操作人；
- 时钟越过 `closes_at` → `EMERGENCY_WINDOW_EXPIRED`（退出码 5），单据置 `EM_EXPIRED`，命令不派发；
- 补丁键超出 `scope.keys` → `SCOPE_VIOLATION`（退出码 5）；
- 紧急单同样经过冲突查找与 `verify`，验证后才能 `archive`。

### 3. 基于**已生效状态**的冲突查找

冲突判断的基准是执行瞬间 `testsvc show` 读出的磁盘生效配置，而不是建单时的快照：

- `KEY_DRIFT`：计划目标键的 `from` 与当前生效值不一致（本场景中 N1 计划基线
  `rate_limit_qps=100`，而 E1 已生效为 400），报告同时给出当前配置来源单号与归档 ID；
- `ARCHIVE_PROTECTED_KEY`：前向写入会改动归档保护键且值不同；
- 回滚侧还有 `ROLLBACK_BASE_DRIFT`：回滚目标键在原变更生效后又被别人改动。

冲突时写入 `state/conflicts/*.json` 并把单据置 `CONFLICT`，**在派发任何变更命令之前阻止**。

### 4. 执行回执丢失 → 以生效状态对账

`exec --fault lose-receipt` 会让真实命令照常执行（副作用落盘、命令台账记录 `raw_rc`），
但工作流层收到“回执未知”，单据进入 `RECEIPT_UNKNOWN`（退出码 7），且**禁止盲目重复执行**。
`verify` 随后比对 `config.json` 当前值与 `effects.jsonl` 效果台账：

- 证据匹配 → 生成 `state/receipts/<ID>-attemptN.reconstructed.json`，事件
  `RECEIPT_RECONCILED`，单据转 `VERIFIED`，并补全 `applied` 记录；
- 不匹配 → `VERIFY_FAILED`（退出码 4）。

### 5. 事后归档与回滚守卫（防止普通回滚覆盖紧急修复）

紧急修复验证后执行 `archive`：把修复后 `config.json` 复制到
`state/archive/snapshots/ARC-<E>.post.json`、计算 sha256、写入不可变归档记录
（保护键、补丁、窗口、效果序号、前后快照）与 `state/archive/index.json`。

回滚分三种模式，守卫对每种模式都先对照归档：

- `baseline-snapshot`（旧预案的整份基线恢复，**高危**）：若快照中某个归档保护键的旧值
  与当前生效值（=归档保留值）不同，判定 `ARCHIVE_PROTECTED_REVERT` 并阻止，报告给出
  本会执行的 `testsvc restore ...` 命令但不派发；
- `pre-apply-snapshot`：恢复本次执行前的新鲜快照，同样过守卫；
- `scoped`（默认、安全）：只逆向本单**实际生效补丁**涉及的键（值取自效果台账的 `before`），
  先做基线漂移检查与归档保护键检查，再执行 `testsvc patch`。

因此本场景中 RB-N1-1 的整份回滚被拦，而 RB-N1-2 的键级回滚合法执行——紧急修复
`rate_limit_qps=400` 得以保留。若确需改动归档保护键，正确路径是新建一张经两段确认的
普通变更（或新的紧急变更），而不是回滚旧单。

### 6. 配置来源溯源

`opsctl provenance` 汇总当前配置每个键的最终值、最近一次实际触碰它的效果记录来源
（`BASELINE` / 普通单 / 紧急单+归档 / 回滚单）与台账证据，并列出归档保护、过期紧急单、
被拦截回滚；完整 JSON 写入 `state/provenance.json`。

## 命令参考

```text
opsctl [--workdir DIR] [--virtual-clock] <command>

  init                                      初始化工作目录与 test-svc
  clock init|show|advance N|set --at ISO    虚拟时钟（重放/演练）
  new normal --id ID --title T --set k=v …  创建普通变更（可重复 --set）
  approve ID --by U [--note …]              普通变更第 1 段确认（审批）
  confirm ID --by U [--note …]              普通变更第 2 段确认（执行授权）
  rebase ID [--drop-key K …] --by U         冲突后按生效状态重整（确认重置）
  exec ID [--fault lose-receipt]            执行（先做生效状态冲突查找）
  verify ID                                 验证 / 回执对账重建
  emergency create --id E --set k=v --ttl S [--scope-keys K …] --by U
  emergency exec E --break-glass [--fault lose-receipt] --by U
  archive E [--by U]                        紧急修复事后归档
  rollback N --mode scoped|baseline-snapshot|pre-apply-snapshot [--by U]
  provenance                                最终配置来源报告
  effective [--key K]                       读取当前生效配置
  status / list                             仪表盘 / 单据列表
  audit [--cr ID]                           事件审计流
  commands                                  实际执行命令台账
  conflicts                                 冲突/拦截报告清单
  archives                                  归档清单
  shell                                     交互式 REPL
  replay [--dir DIR] [--keep]               确定性故障重放
```

退出码：`0` 成功；`2` 门禁/状态机拒绝；`3` 生效状态冲突；`4` 验证失败；
`5` 紧急窗口/范围拒绝；`6` 归档守卫阻止回滚；`7` 回执丢失待对账；`10` 未找到。

## 目录结构

```text
/workspace
├── opsctl                  # 终端入口（bash → opsconsole/main.py）
├── replay.sh               # 一键重放
├── run_tests.sh            # 测试入口
├── Makefile
├── README.md
├── docs/replay-transcript.txt   # 本次重放的完整真实记录
├── bin/testsvc             # 测试服务控制面：真实改 config.json、效果台账、快照/备份
├── opsconsole/             # 控制台包（纯标准库）
│   ├── cli.py              # argparse 命令、REPL、渲染接线
│   ├── workflow.py         # 状态机/冲突/对账/归档守卫/溯源（领域规则）
│   ├── replay.py           # 28 步脚本化重放 + 23 条不变量校验
│   ├── store.py            # 单据 JSON、events/commands JSONL、归档索引
│   ├── runner.py           # 子进程执行、命令留痕、故障注入
│   ├── service.py         # testsvc 客户端
│   ├── clock.py            # 真实/虚拟时钟
│   ├── render.py           # 终端表格与报告
│   └── constants.py        # 状态、退出码、冲突类型
└── tests/test_console.py   # 8 个 unittest 用例
```

重放/运行产物位于 `run/` 与 `.ops-work/`（已在 `.gitignore`）。

## 测试覆盖

`tests/test_console.py` 通过真实子进程调用 `bin/testsvc` 与 CLI，覆盖：

- 两段确认缺一不可、修订后确认失效；
- 紧急变更的 break-glass、窗口过期、范围越界；
- 陈旧计划被生效状态冲突拦截且不产生变更命令，rebase 后成功；
- 回执丢失后 `verify` 对账重建、不重复执行、未对账禁止重跑；
- 归档守卫阻止 `baseline-snapshot` 回滚（restore 命令不落台账），scoped 回滚保留紧急修复，
  provenance 来源正确；
- 完整 `run_replay` 端到端 23 条不变量；CLI `--help` 与管道 REPL 冒烟。
