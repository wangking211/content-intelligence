# RI-CI-DT-E2E-005 — CI Local Pilot Status

日期：2026-12-15  
CI code/docs：`df0b7d5`（运行代码 `0214ee5`，本轮无 CI 代码变更）  
RI code：`b9e3036`  
DT baseline：`0352384`  
状态：**BLOCKED_OWNER**

## 1. 结论

CI 本轮没有新增采集或导出代码。E2E-005 要求的本地 fixture HTTP 实际采集、ContentItem/revision/内容摘要记录、真实 snapshot/CDC 导出、许可记录均未执行。

原因：`05_OWNER_CHECKLIST.md` 中本地 fixture HTTP 采集、测试 provider、测试租户/测试发布/清理授权均未批准。按包内规则，缺失授权为 **BLOCKED_OWNER**。

## 2. 已有契约（沿用 E2E-003/004）

- `publish_dataset_exports`、`publish_change_segment` 的 immutable generation/catalog/segment/hash 契约。
- strict rights 过滤、空 segment 边界、segment 链/游标/hash 校验。
- RI 消费侧已修复 bootstrap/incremental/resync 分离；本轮 RI `b9e3036` 进一步阻止已有 state 被 bootstrap 覆盖、持久化 pending/resync failure。
- 未新增队列、CDC HTTP、发布者 PKI 或第二套 Data Hub。

## 3. Acceptance 状态

| 编号 | 状态 | 说明 |
|---|---|---|
| 02 | BLOCKED_OWNER | 未实际启动 fixture HTTP 源，未走真实采集 connector |
| 03 | BLOCKED_OWNER | 未生成 E2E-005 actual snapshot/CDC |
| 19 | PARTIAL | RI 消费者 bootstrap/incremental 语义有 UNIT 证据；无真实 CI runner 联调 |
| 20 | PARTIAL | 空段/链/hash 有 UNIT 证据；无真实 receipt/cursor pilot |
| 23 | PARTIAL | tamper/gap/resync 测试；无 actual CI export |
| 24 | PARTIAL | store/tenant 隔离测试；无独立进程 pilot |
| 27 | BLOCKED_OWNER | SFTP 固定 host key/专用账号/发布者身份未批准 |

## 4. 未完成

- 本地 fixture HTTP 源与真实采集日志。
- 实际 JSONL/SQLite snapshot、CDC segment、前后 cursor/receipt。
- 测试权限记录、测试发布/撤权/清理。
- 受信传输/发布者身份；需 owner 批准。
- 在审批前不宣称 CI 业务闭环或 LOCAL_BUSINESS_GO。
