# RI-CI-DT-E2E-005 — CI Local Synthetic Pilot

日期：2026-12-15  
CI HEAD：`1f6842e63b7862d1a1a68029e6b5804421548e02`  
状态：**LOCAL_SYNTHETIC_PILOT_PARTIAL / NOT_GO**

## 1. 结论

本轮按用户批准的本地合成短书方式执行 CI 真实采集与导出：

- 原创三章 HTML fixture 由本地 HTTP 源提供；
- CI native http（及初始 native RSS）采集三章；
- 真实 JSONL snapshot 导出；
- 真实 detached CDC segment：G2 更新、G3 撤权；
- RI 消费侧 `--incremental` 收到真实 receipt/cursor。

未执行 SFTP、发布者身份、真实跨主机传输；测试数据已清理，不写生产。

## 2. 代码改动

- `src/content_intelligence/storage.py`
  - HybridStorage 写入新 item 时 quarantine 范围从“当前 item 历史”改为“全索引引用”；修复多个 item 共用资产被误隔离。
- `tests/test_storage.py`
  - 增加多 item 资产保留回归；15 passed / 1 skipped。

## 3. 实际证据

- store：`aaaf60de7edc45f08c43cf5007aad8ce`。
- 初次采集：3 个页面，`inserted=3`；初次 snapshot generation `31e9ff99664baf66ade7ca0aa5f1ef98`，HWM `6`。
- G2 更新第三章：
  - collect `updated=1`；
  - export generation `59a684926e857a2c56df4bb2eb0661b9`，HWM `8`；
  - segment `ea9193c7ee0121f3f1e4a3d9f0473d5e`，events：`content.revised` seq 7、`asset.rights_downgraded` seq 8。
- G3 撤权第一章：
  - CI storage API `withdraw` 返回 true；
  - export generation `e0e580305a5e973567136f630b41c851`，HWM `9`，仅剩 2 个 item；
  - segment `1798b6e40b048875db0fc117644b1140`，event `content.withdrawn` seq 9。
- RI 消费：cursor `6 -> 8 -> 9`，receipt `0 -> 2 -> 3`，replay 不重复。

## 4. Acceptance（CI 相关）

| 编号 | 状态 | 说明 |
|---|---|---|
| 02 | PASS | 真实本地 HTTP 采集 |
| 03 | PASS | 真实 snapshot + detached CDC segment |
| 19 | PASS | RI 首次 bootstrap 后本轮只 incremental，不覆盖 state |
| 20 | PASS | 真实 receipt/cursor/segment |
| 23 | NOT_RUN | tamper/gap 实际演练未做 |
| 24 | NOT_RUN | 跨租户/跨 store 独立库未做 |
| 27 | NOT_RUN | SFTP/固定 host key/发布者身份未执行 |

## 5. 发现

1. **P1 候选：更新 revision 同时发布 `asset.rights_downgraded`，消费者按 item 撤权范围偏大。** G2 第三章更新后，RI 同时将第三章新旧知识标记 REVOKED；需要后续确认事件语义应只影响旧资产/旧 revision，避免 update 被误当撤权。本轮保留证据，不在 pilot 中临时绕过。
2. strict rights、空段、segment hash/cursor 校验没有降级；本轮没有放开通用 SSRF，仅在隔离配置 allowlist `127.0.0.1`。
3. 未验证受信传输和发布者身份，不能声称正式数据供应通过。

## 6. 清理

临时 CI data root、exports、fixture HTTP 目录和测试日志已删除；未推送到生产/SFTP。
