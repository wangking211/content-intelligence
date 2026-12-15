# RI-CI-DT-E2E-003 — Content Intelligence Export Contract

日期：2026-12-15  
CI baseline：`d39ffde`（本轮无产品代码变更）  
RI code：`00ef4c2`  
DT code：`e70dfe7`  
状态：**PARTIAL / BLOCKED_OWNER**

## 1. 结论

CI 已能导出不可变 snapshot generation 和 detached CDC segment；RI 本轮新增的 `load_change_segment` 已验证可直接读取同一套 CI catalog/manifest/segment 文件。完整 CI → RI → DT 联合链路与可信传输仍未完成。

未新增 CI 队列、发布者 PKI、数据库或第二套导出 registry；沿用现有 `exports.py` 的 generation/manifest/catalog 与 `changes --publish-segment` 契约。

## 2. 本轮验证

实际 CI 包生成数据（`SQLiteStorage` + `publish_dataset_exports` + `publish_change_segment`）后，RI 直接读取：

```text
ci_cursor 2 loaded 0 2 events 2 resync False
PASS
```

覆盖点：

- snapshot catalog 与 JSONL generation manifest 绑定；
- segment manifest/artifact 路径、schema、store_id、from/to、event_count；
- RI 侧 hash/size、previous_segment_id 链、游标、tamper、gap/resync、严格过滤空段边界；
- CI 现有 data hub/CDC 测试 25 passed。

## 3. 测试

```text
CI tests/test_ci011_data_hub.py     25 passed
RI tests/unit                       942 passed
```

## 4. 未完成 / BLOCKED

- SFTP 固定 host key、专用只读账号、受控来源目录：需环境 owner 批准，未启用。
- 发布者身份/签名：SHA-256 完整性不能替代发布者身份；本轮未新增 PKI/HMAC 信任配置，不宣称可信发布。
- 完整 fixture HTTP 采集 → RI 预览/确认 → 独立许可 → 加工 → 人审 → 发布 → 撤权联合：未执行。
- 真实独立主机、模型 provider、浏览器/移动端、课程/练习/反馈闭环：未执行。
- 本轮未写生产、未自动部署、未使用生产令牌/个人数据。

## 5. 下一步

1. 环境 owner 批准测试 SFTP host key/账号/目录后，增加只读拉取与原子 staging 切换。
2. 由 CI 发布者提供签名身份方案（优先复用现有基础设施，不新建 PKI），RI 在信任配置为空时 fail closed。
3. 运行 Phase B 完整合成链路，再评估 Phase C。
