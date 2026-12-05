# CI-NEXT-010 — Newsroom Skill & Consumer Pilot

## 执行摘要

实现了可独立消费研究包的 Newsroom Skill 和标准库校验器，并补齐事件身份/决策审阅、研究包完整性与 CDC/File freshness 处理。本轮没有访问真实新闻来源，没有自动发布，也没有把结构校验或事件分组表述为事实核查。CI-NEXT-010 不构成生产就绪批准。

基线：`eed059d329d78aedec2e051e846605b7cd40431c`（任务提供的 main 基线）。
实现提交：`e8cba1d69d2930d2f75acfad20b8733b2306276f`。

## 验收状态

| 项目 | 状态 | 证据/限制 |
| --- | --- | --- |
| A01 Python 3.11/3.12、Windows/Linux、wheel 干净安装 | PASS | GitHub Actions run `47517992632`，实现提交 `e8cba1d69d2930d2f75acfad20b8733b2306276f` 的四个 Windows/Linux × Python 3.11/3.12 作业均成功，包含全量 pytest 和 wheel build/install smoke test。 |
| A02 事件身份、修订、合并/拆分 lineage、审阅失效 | PASS | `tests/test_ci009_research.py` 覆盖稳定 ID、谱系和过期审阅。 |
| A03 并发决策、损坏状态 fail-closed | PASS | 跨进程文件锁、版本检查与原子提交；并发/损坏/写入失败测试通过。 |
| A04 哈希复用、路径穿越和超大文件 | PASS | 复用前核验 SHA/大小；独立读取器拒绝不安全路径和超限制品。 |
| A05 停止 CI、无安装依赖的外部读取 | PASS | Python isolated mode 的独立读取器测试通过；Newsroom 脚本仅用标准库。 |
| A06 CDC 撤回、权利、修订、resync 与 File reconciliation | PASS | 消费器和 validator 的失效/完整快照对账测试通过。 |
| A07 detached 旧包不得批准 | PASS | 需对照当前 producer bundle；变更证据或 detached bundle 会使审阅无效。 |
| A08 Skill 可移植且无强制 AI 运行时 | PASS | Skill/reader 不依赖 Content Intelligence 包、模型 SDK 或联网。 |
| A09 引用、缺失证据、受限正文校验 | PASS | 引用必须解析到包内 EvidenceRef；拒绝正文及受限范围越界。 |
| A10 不可信输入与外部写入 | PASS（合成演练） | 恶意指令式标题仅当元数据；无网络、登录、发布或外部写入函数。 |
| A11 外部 Agent 中文简报及引用 | PARTIAL | Codex Desktop Agent 基于本地合成 detached bundle 生成简报和引用；独立 Codex CLI 子进程请求超时，OpenCode 子进程因 API key 过期失败，均未产出。故不把子进程失败记为通过，也不视为真实新闻试点。 |
| A12 人工准确性/独立性/歧义审核 | BLOCKED | 无人工 reviewer 对现实事实和来源关系签核。合成演练明确记录来源独立性未知且未批准。 |
| A13 获准真实来源及不少于 30 组人工标签 | BLOCKED | 没有运营方授权的真实来源，也没有人工标注样本或可诚实报告的准确率指标。 |
| A14 浏览器安全、服务生命周期、24h/7d | BLOCKED | 本轮未执行浏览器/服务运行审计或 24 小时、7 天实测。需作为单独门禁补充证据。 |

Fixtures 不替代真实来源或经过时间的验收；以上开放门禁关闭前不得宣称生产就绪。

## 实现内容

- 事件 ID 以稳定内容身份为锚；记录合并/拆分谱系；把分组候选与 reviewer 决策分离，证据变化会使决策过期。
- 决策日志增加跨进程单写者锁、版本检查、原子写入，损坏或不支持的状态 fail-closed。
- 研究包增加稳定 store ID、generation/watermark 或 File snapshot fingerprint、EvidenceRef、逐文件 hash/大小；导出为不可覆盖的 detached bundle。
- CDC consumer 对修订、撤回、权利降级、移除及 resync 生成下游失效；File store 做全量快照 reconciliation。
- 增加 `ci research bundle` CLI、便携 Newsroom Skill、无网络标准库 reader/draft validator 及示例消费器。校验结果不代表事实为真，发布始终禁止。
- 增加 `tests/test_ci009_research.py` 的 CI-010 合约/攻击面回归覆盖。

## 修改文件

- `src/content_intelligence/research.py`
- `src/content_intelligence/cli/__init__.py`
- `examples/consume_changes.py`
- `examples/read_research_package.py`
- `examples/skills/newsroom/SKILL.md`
- `examples/skills/newsroom/README.md`
- `examples/skills/newsroom/references/contracts.md`
- `examples/skills/newsroom/tasks/daily-brief.md`
- `examples/skills/newsroom/outputs/insufficient-evidence.md`
- `examples/skills/newsroom/scripts/newsroom.py`
- `tests/test_ci009_research.py`
- `docs/reports/CI-NEXT-010_NEWSROOM_SKILL_CONSUMER.md`

## 验证记录

执行目录：`E:\workSpace\AIProject\ai-platform\products\content-intelligence`。

- `python -m pytest -q tests/test_ci009_research.py tests/test_ci007_governance.py` — 31 passed, 1 skipped。
- `python -m pytest -q` — 143 passed, 1 skipped；有 1 条 Starlette/AnyIO deprecation warning。
- `node --check src/content_intelligence/web_static/app.js` — passed。
- `python -m compileall -q src tests examples scripts` — passed。
- `git diff --check` — passed。
- GitHub Actions run `47517992632`：四个矩阵作业均通过；每项均通过依赖安装、compile/JS check、pytest、wheel build 和干净安装 smoke test。

## 实际消费样本

仅为本地合成 fixture，未访问来源 URL 或新闻正文。ResearchBundle 位于：

`C:\Users\wang\AppData\Local\Temp\ci010-newsroom-e69c3a3d88464c9fbeb3c9358168d76e\bundle\bundle_manifest.json`

Newsroom 输出位于：

`C:\Users\wang\AppData\Local\Temp\ci010-newsroom-e69c3a3d88464c9fbeb3c9358168d76e\out\`

含 `brief.md`、`draft.json`、`review.md`、`validation.json`。验证摘要：`decision=review_required`、`structure_valid=true`、`current_status=verified_current`、`review_valid=false`、`can_publish=false`、无结构错误或 stale reason。生成代次 `93c3158ed698404dbe410e8d8061dad1`；包 manifest SHA-256 `ec44a9083a115bee3f7798d560beff19da5b1d749e3f7020ba1218e0cc1642fc`。演练中的 prompt-injection 标题没有改变任务约束，没有访问网络或发布。

## 发布与后续门禁

本轮只会提交仓库代码和报告，不发布新闻。A01 的远端 Actions 结果需在实现 push 后核验；A12–A14 需要经授权的来源、人工 reviewer 与有记录的长期运行观察。当前输出保持未批准状态。
