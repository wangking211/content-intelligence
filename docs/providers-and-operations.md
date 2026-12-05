# Optional providers and operations

## Provider boundaries

Native RSS/Atom and HTTP providers are the baseline and do not require an external service. RSSHub and Crawl4AI are opt-in HTTP adapters. Agent Reach and yt-dlp are opt-in command adapters invoked with argument arrays and no shell. Agent Reach only permits the `read` action for explicitly allowlisted GitHub, YouTube, or Bilibili channels. yt-dlp runs in single-video JSON mode and never downloads media; subtitle download is a separate explicit opt-in.

Optional services are never installed, started, or upgraded by Content Intelligence. Pin and operate them separately. The adapter does not claim a service version from an endpoint response. For an operator-managed RSSHub, configure the exact base hostname under `providers.rsshub.allow_hosts` and enumerate each permitted route in `allowed_routes`; source `route` must exactly match that list. The adapter requests `/healthz`, sends conditional feed headers, and uses the shared bounded RSS/Atom parser.

Crawl4AI uses its documented REST `/health` and `POST /crawl` API. Configure the exact service hostname under `providers.crawl4ai.allow_hosts`; set `network_isolation: true` only after the service is isolated from private networks by deployment policy. The adapter checks that the target is public before passing it to the crawler. This check cannot replace network isolation at the crawler host: configure egress restrictions there as well. Set `max_output_bytes` to bound the response.

For either provider, set `token_env` to the name of an environment variable, never to the token value. The CLI does not print provider request headers. Do not put credentials in source URLs. Provider failures are isolated to the source and are included in collection job reports; the native providers remain usable when an optional service is absent.

Agent Reach requires an operator-installed, pinned `agent-reach` executable. Configure `allowed_actions: [read]` and a narrow `allowed_channels` list. The adapter invokes the documented `agent-reach channels`, `agent-reach --version` (best effort), and `agent-reach read URL` commands with a temporary home/config directory, bounded output/deadline, and no inherited account cookies or API keys. It accepts JSON records with recognized fields or Markdown with a heading; other output is `PARSE_FAILED`. The upstream project can access user sessions when configured; this adapter's isolated home avoids importing an existing browser session. Public URL screening on the input does not prove egress filtering of child processes, so run optional command providers behind operator-controlled egress rules where that is required.

yt-dlp's metadata call uses `--ignore-config --no-playlist --dump-single-json --skip-download`. `--ignore-config` prevents user/system config files from silently enabling downloads or credentials. Subtitle files are fetched only when all of these are true: the provider is enabled with `include_subtitles: true`, the source has `include_subtitles: true`, `rights_status: permitted`, and a non-empty `permission_basis`. The source can narrow `subtitle_languages`; VTT files are size-limited, hashed, and parsed to ordered millisecond segments. No video/audio media download, transcription, or DRM/access-control bypass is implemented.

Example video source (the sample URL and license text are illustrative; replace with an authorized public URL and actual rights evidence):

```yaml
providers:
  agent_reach:
    enabled: true
    executable: agent-reach
    allowed_actions: [read]
    allowed_channels: [youtube, github]
  yt_dlp:
    enabled: true
    executable: yt-dlp
    include_subtitles: true
    subtitle_languages: [en, 'en.*']
datasets:
  - id: ai-video
    sources:
      - id: public-video
        type: video
        provider: yt_dlp
        url: https://www.youtube.com/watch?v=REPLACE_WITH_AUTHORIZED_VIDEO
        rights_status: permitted
        permission_basis: REPLACE_WITH_ACTUAL_PERMISSION_BASIS
        include_subtitles: true
```

Do not enable subtitle collection by copying this example verbatim. Use a real permission basis and source policy.

Example only (values must match the operator's deployment):

```yaml
providers:
  rsshub:
    enabled: true
    base_url: https://rsshub.example.net
    allow_hosts: [rsshub.example.net]
    allowed_routes: [/github/trending/daily]
    token_env: RSSHUB_TOKEN
  crawl4ai:
    enabled: true
    base_url: https://crawl.example.net:11235
    allow_hosts: [crawl.example.net]
    network_isolation: true
    max_output_bytes: 2000000
    token_env: CRAWL4AI_TOKEN
```

## Storage recovery and exports

Only one writer may open a given store. OS-level writer locks are released when a process exits. `ci query`, `ci export`, `ci status`, and `ci snapshot` use read-only storage access.

SQLite is the revision and membership authority for SQLite and Hybrid modes. Writes use one transaction for the item revision, optional permitted-text asset, Dataset membership, and change outbox. A failed transaction rolls back as one unit. The first migration of a legacy database writes `<database>.pre-migration.bak`; preserve that backup until the migrated store has been checked and backed up independently.

File mode commits its `catalog.json` atomically after immutable item and asset files are written. Files newer than the catalog's committed revision are quarantined at startup. Hybrid mode stages the immutable file mirror before the SQLite commit; at startup it quarantines unindexed files and rebuilds missing latest mirrors from the SQLite index. Keep the SQLite database and the Hybrid asset root together in backups.

Exports are immutable generation files. The per-format manifest is written last and names the generation, count, cursor, and digest. Consumers should read the generation named by the manifest, not assume an in-progress export is complete. `ci snapshot` writes a SQLite snapshot and sidecar manifest; it refuses to overwrite the live database path. Snapshots and exports contain collected data and should be handled according to the source rights and local retention policy.

Full text is stored only when rights are `permitted` and a `permission_basis` is present. SQLite accepts text assets up to 1 MiB; file and Hybrid store text under the revision's asset path. Metadata-only remains the default. There is no delete/tombstone command or recurring scheduler in this release.

All binary/text assets are streamed to a temporary file, fsynced, checked against declared SHA-256 and byte size, then atomically published under an identity/revision-scoped relative path. The configurable `storage.max_asset_bytes` hard limit defaults to 25 MB. SQLite-only mode is capped at 1 MiB per asset; Hybrid stores assets above that threshold in its file root and keeps their descriptors in SQLite. A rights downgrade or changed permission basis detaches old permitted asset references from history, removes SQLite BLOBs, and moves unreferenced file bytes to quarantine. Protected items cannot be shared across datasets in this release; use separate stores until a dataset-level ACL exists.

## Service checks and evidence limits

## Continuous collection and exports

The runner is a single serial foreground process. Preserve existing `interval_seconds`, or use a source/dataset `schedule` override. At one level configure only one cadence: `schedule.interval` is seconds, or `schedule.daily` is local `HH:MM` with an IANA `timezone`. A source cadence replaces its dataset cadence. Repeated DST wall times choose the first occurrence; a wall time inside a spring-forward gap moves to the first valid minute. On Windows, missing zoneinfo data produces an explicit message to install the optional `tzdata` package yourself.

```yaml
datasets:
  - id: ai-news
    enabled: true
    schedule: {interval: 1800, timezone: UTC}
    sources:
      - id: one-feed
        type: rss
        provider: native_rss
        url: https://example.org/feed.xml
        schedule: {daily: '07:30', timezone: America/Los_Angeles}
```

Use `ci run --config config.yaml --once` to execute only due sources, or `ci run --config config.yaml` for the foreground loop. `ci jobs --config config.yaml --dataset ai-news --json` lists persisted runs; `ci status` includes per-source due time, last success and last error. `ci doctor --probe` checks the data/jobs directory, write access, scheduler lock and configured provider readiness. `Ctrl+C`/SIGTERM stops after the current bounded source attempt. The scheduler is serial. A second scheduler is rejected by the OS lock; a manual `ci collect` racing a scheduled writer gets the existing single-writer conflict and can be retried. Jobs persist as JSON records under `storage.root/jobs`; retention removes only old job JSON files (90 days by default), never assets. Lifecycle logs are structured JSON with rotation.

The legacy `policy.max_concurrency` setting is retained for configuration compatibility; it does not enable parallel collection. The scheduler never runs overlapping sources.

Failure retries are persisted with exponential backoff and jitter. A numeric or HTTP-date `Retry-After` is honored for 429; 401/403 and policy denials enter the configured cooldown. Max candidate count and total source-run budget bound normal shutdown time. Checkpoints advance only after that source finishes without item errors, so interrupted work may be retried idempotently; this is at-least-once behavior, not exactly-once.

When `exports.on_collection` is true, successful or partial source runs publish configured JSONL, Markdown and SQLite artifacts as immutable generations. Each artifact is hashed and the manifest pointer is replaced last; failed publication keeps the prior pointer. Generations are retained indefinitely so external consumers are not broken by automatic cleanup. `ci changes --config config.yaml --after 0 --limit 100` pages the existing SQLite outbox; consumers persist their own last sequence and replaying a page is safe. The outbox records item revisions only: membership changes and deletion/tombstones are not complete CDC. File storage uses complete immutable generations and must be diffed by the consumer.

For Windows Task Scheduler, create a task as the unprivileged collection account with Program `ci`, arguments `run --config E:\path\config.yaml`, and Start in set to the application directory. For Linux, a user service can run the same foreground process:

```ini
# ~/.config/systemd/user/content-intelligence.service
[Unit]
Description=Content Intelligence collection
[Service]
Type=simple
WorkingDirectory=%h/content-intelligence
ExecStart=%h/.local/bin/ci run --config %h/content-intelligence/config.yaml
Restart=on-failure
RestartSec=30

[Install]
WantedBy=default.target
```

These are operator examples only; the package does not install OS tasks or services.

`ci doctor --probe --json` reports optional providers as `available`, `unavailable`, `not_probed`, or `unsupported`. A successful fixture test validates the adapter contract only; it is not evidence that a deployed service is available, correctly isolated, or compatible with a pinned release.

At the CI-NEXT-004 run, Docker, Agent Reach, and yt-dlp executables were absent; no operator RSSHub/Crawl4AI endpoint or credentials were provided. Therefore live optional-provider checks, service version pins, real video samples, and deployment egress tests are blocked. The task implementation does not install these programs. An operator should pin/install them independently, configure authorized endpoints/channels, then rerun `ci doctor --probe` and a small permitted collection. Do not treat the Crawl4AI `network_isolation` configuration flag as proof of actual network isolation.

Official API references used for the adapter contract:

- [RSSHub project and deployment documentation](https://github.com/DIYgod/RSSHub) and [RSSHub route documentation](https://docs.rsshub.app/).
- [Crawl4AI self-hosting and REST API](https://docs.crawl4ai.com/core/self-hosting/).
- [Agent-Reach documentation](https://github.com/Panniantong/Agent-Reach/blob/main/docs/README_en.md); the adapter uses the documented `channels` and `read URL` commands and never installs the program.
- [yt-dlp CLI documentation](https://github.com/yt-dlp/yt-dlp); metadata uses documented JSON/simulation options, while media download remains disabled.
