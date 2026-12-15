# RI-CI-DT-E2E-004 — Content Intelligence Business Closure

日期：2026-12-15  
CI baseline：`62ddea9`（运行代码 `0214ee5`，本轮无 CI 产品代码变更）  
RI code：`2c39733`  
DT baseline：`68ff40f`  
状态：**PARTIAL / BLOCKED_ENV / BLOCKED_OWNER**

## 1. 本轮完成

CI 本轮未修改产品代码；上一轮已验证的 snapshot generation、detached segment、catalog/hash/chain 合同继续有效。

RI 侧根据 E2E-004 修复了消费者语义：

- `--bootstrap`：首次 snapshot 导入。
- `--incremental`：只读取冻结的 verified segments，绝不先 apply full snapshot。
- `--resync`：显式全量 reconciliation。
- 旧 `--changes` 兼容：已有绑定 state 时只跑 incremental，不再先 snapshot 跳过事件。
- state 按 tenant/workspace/owner/store/dataset 精确绑定；store 不一致 fail closed。
- 空 `data_root` 拒绝，不再解析为 CWD。
- 冻结 snapshot + changes catalog，避免 active pointer 混代。
- resync 持久化；预算耗尽为 `incremental_pending`，可继续追赶。

## 2. 验证

```text
CI data hub tests（既有轮次）       25 passed
RI E2E-004 targeted tests           44 passed
```

未重新执行真实 CI fixture HTTP 采集、实际 RI 加工和人审/发布，因此不能宣称业务闭环 PASS。

## 3. Acceptance 状态

| 编号 | 状态 | 说明 |
|---|---|---|
| 01 | NOT_RUN | 未重新跑本地 fixture HTTP 实际采集 |
| 02 | PASS | 既有 strict rights/data hub 测试 |
| 03 | PASS | 实际 snapshot/segment 文件与 RI 验证读取（E2E-003 + E2E-004 segment 测试） |
| 04 | PASS | RI preview/confirm 测试 |
| 05 | PASS | RI 独立权利/ACL 测试 |
| 19 | PARTIAL | RI CLI 模式单测；未跑真实 CI runner 增量 |
| 20 | PARTIAL | segment/chain/empty boundary 测试；同页 revise+withdraw 真实业务链未跑 |
| 22 | PARTIAL | 重放/重启 importer 测试；CLI 真实重启未跑 |
| 23 | PASS | 缺段/篡改/持久 resync 测试 |
| 24 | PASS | store/tenant/workspace/owner 隔离测试 |
| 27 | BLOCKED_OWNER | SFTP 固定 host key/专用账号/发布者身份未批准 |
| 29 | PASS | 无生产写入、无自动部署 |

## 4. 未完成

- 实际 fixture HTTP 采集与真实导出日志。
- RI 独立许可、实际加工、人审、Corpus 发布、DT 课程/练习闭环。
- SFTP 可信传输/发布者签名，需环境 owner 批准。
- 真实模型、浏览器/移动端、独立主机未跑。
