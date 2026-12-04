# 数据与接口契约 v1

ContentItem 通用字段见 schema/content-item.schema.json。id 为稳定来源身份（平台+外部 ID，或规范化 URL）；revision 为版本号；内容哈希用于识别内容变化，不把不同来源的相同转载合并成一条来源记录。保留关联的来源，后续可做事件归并。published_at 不明时 null，不用 fetched_at 冒充。统一 UTC ISO8601 时间。dataset_id 与内容关系可多对多。rights 默认 unknown，未知权限不得自动下载整段媒体或再发布。正文保存须符合来源授权；可退化为元数据和链接。字幕需记录原始/自动生成/转录类型及语言，不能将转录当原始字幕。

## 文件布局
```
data/
  datasets/<dataset>/items/<id>/<revision>/item.json
  datasets/<dataset>/items/<id>/<revision>/content.md
  datasets/<dataset>/items/<id>/<revision>/subtitle.vtt
  datasets/<dataset>/items/<id>/<revision>/raw.html
  exports/<dataset>/catalog.jsonl
  exports/<dataset>/changes.jsonl
  exports/<dataset>/manifest.json
  index.sqlite
  logs/
```
资产路径相对数据根目录；禁止绝对路径及 ..；每项资产标明 MIME、SHA256、大小、权利状态。目录示意按权限与采集策略选择实际文件，不要求每项都有原始 HTML。manifest 包含 schema_version、generation、created_at、cursor、记录数、哈希。changes 记录 sequence、id、revision、operation（upsert/delete），删除支持 tombstone；消费者按 sequence 幂等读取，游标过期时全量刷新。导出通过 staging + 原子切换 manifest 实现一致性。

## SQLite
建议表 sources、datasets、dataset_items、items、item_revisions、assets、jobs、source_checkpoints、change_outbox。唯一约束 source identity + revision；事务维护状态，迁移版本化。公开只读视图 v_content_items_v1、v_content_assets_v1、v_dataset_items_v1，含 id/revision/type/title/source_url/published_at/fetched_at/rights/status；仅返回已提交记录。使用参数化 SQL。只读快照包含公开视图和必要数据，不包含凭证或内部敏感日志。

## Provider 契约（建议 Python Protocol）
`health() -> HealthResult`；`discover(source, checkpoint) -> DiscoveryPage`；`fetch(candidate, policy) -> FetchResult`。capabilities 描述支持类型、搜索/订阅/正文/字幕；不支持返回 UNSUPPORTED。结果含 provider/version、source_url、fetched_at、payload/asset refs、provenance、错误码。错误码 AUTH_REQUIRED、RATE_LIMITED、TIMEOUT、UNAVAILABLE、POLICY_DENIED、PARSE_FAILED、UNSUPPORTED。禁止暴露 secret。

## CLI（待实现）
```
ci init --config config.yaml
ci doctor --config config.yaml
ci collect --dataset ai-news --once
ci run --config config.yaml
ci status --dataset ai-news
ci query --dataset ai-news --type article --limit 20
ci export --dataset ai-news --format jsonl
ci export --dataset ai-news --format markdown
ci snapshot --output ./exports/snapshot.sqlite
```
命令支持非交互模式、明确退出码和 --json（适合外部 Agent）；部分来源失败必须有明确结果，不静默成功。
