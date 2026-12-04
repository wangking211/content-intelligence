# 总体架构与部署

```mermaid
flowchart TD
 S[RSS / Web / Video / API] --> P[Optional Provider Adapters]
 P --> C[Collection runner]
 C --> N[Normalize / deduplicate]
 N --> D[(SQLite index and state)]
 N --> F[Immutable content files]
 D --> E[Versioned exports]
 F --> E
 E --> M[MindOS / RI / external readers]
```

## 边界
Content Intelligence 负责发现、采集、基础提取、标准化、去重、存储与导出。Reading Intelligence 负责知识提炼、Wiki、知识库；SkillSeekers 负责技能生产；MindOS 负责编排与内容生产。产品之间不要求在线互调。News Intelligence 只是数据集配置及外部消费场景。

## 运行拓扑
单机默认：CI CLI/worker + SQLite + 本地文件；原生 RSS/HTTP 无需第三方服务。可选 RSSHub HTTP、Crawl4AI REST、Agent Reach CLI 独立运行环境；不默认启动，不绑定主程序发布周期。部署配置单独放 deployments/，服务仅内网可访问，版本固定。Agent Reach 仅使用已授权的独立会话，不自动复制浏览器账号；渠道可禁用。视频优先元数据和字幕，后续按授权增加 yt-dlp/转录组件。首次开发验证实际 CLI 命令和 REST 协议，不把示例当成上游接口。

## 逻辑目录
src/content_intelligence/{core,sources,collectors,processors,storage,datasets,scheduler,exporters,cli}/；config/；profiles/；deployments/；tests/；docs/。可按已有仓库调整，禁止为此迁移其他产品。

## 数据流及故障隔离
Source → discover → fetch/extract → normalize → validate → persist → export。采集器提供 capability/health/discover/fetch；统一结果和错误类型。单个来源失败仅标记对应 job，其他来源继续；429 尊重 Retry-After，网络错误指数退避，永久错误不无限重试。限制并发和请求速率，维护每来源游标/ETag/Last-Modified。成功提交后才更新游标。允许手动补采。单进程调度锁防重入；重启恢复超时 running job。

## 存储
支持 file、sqlite、hybrid 三种模式。file 模式以原子提交的 item manifest 为权威，不需要数据库；sqlite 模式正文与元数据入库，大媒体仍可引用外部授权文件；hybrid 默认以 SQLite 为提交索引，文件为不可变资产。先写临时文件、校验哈希、同文件系统原子 rename，再事务提交索引；索引成功后输出变更记录（由持久化 outbox 可重放）；孤儿文件可清理，缺失文件标记并修复，不发布半成品。文件模式采用单写者锁与原子 manifest；导出失败可重试。数据目录不纳入 Git。

## 共享
消费者只读稳定的 versioned JSON/JSONL/Markdown、SQLite 只读视图或一致性快照。禁止外部程序写内部表。SQLite 活库不能直接复制单个 db 文件忽略 WAL；使用 backup API 输出快照。跨服务器第一阶段使用同步后的完整导出或快照，不共享网络盘上的 SQLite 活库。REST/PostgreSQL 后续按需。
