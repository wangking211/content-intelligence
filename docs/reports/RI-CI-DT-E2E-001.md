# RI-CI-DT-E2E-001 — Content Intelligence

日期：2026-12-14  
Commit：`0214ee5`（无代码变更）

## 现状

- Data Hub 已有 immutable snapshot + CDC、catalog/segment manifest、rights fingerprint、artifact hash/size。
- 跨机发布者真实性未实现：没有签名 key/rotation，也没有 mutually authenticated transfer channel；SHA-256 只证明完整性。
- 未启用 strict rights mode；无 owner 批准的 live source。
- 未在 consumer host（无 CI 安装/DB）完成独立 transfer acceptance。

## 结论

**PARTIAL / BLOCKED_OWNER / BLOCKED_ENV**

本轮不新增签名/trusted transfer 代码；该合同需要 owner 决定 key/rotation 或受控传输通道。RI 仍应拒绝无认证的 caller-supplied CDC。
