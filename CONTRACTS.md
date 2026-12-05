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

## CI-NEXT-007: request lifecycle and data governance

Web requests remain JSON spool files consumed only by the foreground Runner. Each file uses schema version 1.0 and the states queued, claimed, running, succeeded, partial, failed, cancelled or interrupted. Claim and queued cancellation take the same OS file lock; only one can win. request_id is the idempotency key and is never reused as the job ID. Claimed records link to a generated job_id, runner_id, timestamps and bounded error codes. On restart, claimed/running records and linked jobs become interrupted, and are not automatically replayed. A source or dataset removed before claim fails with UNKNOWN_SOURCE / UNKNOWN_DATASET; a disabled one fails with SOURCE_DISABLED / DATASET_DISABLED. Running work finishes on its validated config snapshot.

SQLite and Hybrid use the existing change_outbox as an append-only CDC stream. Each event has schema_version, stable monotonic sequence, event_id, event_type, occurred_at, entity_type, entity_id, nullable revision and dataset_id, plus an allow-listed payload. Supported events are content.created/revised/withdrawn, dataset.membership_added/removed, asset.rights_downgraded/quarantined, and resync.required. The command ci changes --page --after N returns a high-water mark, next cursor and has_more; consumers own and persist their cursors and deduplicate by event_id. If retention has removed a cursor's range, the response requires a full resync. Payloads omit body text, permission basis, credentials and local asset paths. File mode does not promise incremental events: each export manifest identifies an immutable full generation.

The command ci backup --output FILE.zip takes the Runner scheduler lock and configured storage writer locks, includes the data root's index, asset files, checkpoints, jobs/requests, export artifacts and manifests, and validates SQLite integrity. Stop a standalone ci collect before backup. The archive manifest stores relative paths, sizes, hashes and component names. The command ci restore --archive FILE.zip --target NEW_DIRECTORY validates every path/hash and SQLite integrity before moving a staging tree into a target that must not already exist. Restore never overwrites active data.

Run python examples/consume_changes.py --config config.yaml --cursor-file consumer-cursor.json for a standard-library consumer example. It writes a consumer-owned cursor atomically and is safe to rerun a page.
