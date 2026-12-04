# Optional providers and operations

## Provider boundaries

Native RSS/Atom and HTTP providers are the baseline and do not require an external service. `rsshub` and `crawl4ai` are opt-in HTTP adapters registered in a static allowlist. `agent_reach` is recognized in configuration so `ci doctor` can report it, but it has no executable adapter and remains `UNSUPPORTED`; enabling it does not run an arbitrary command.

Optional services are never installed, started, or upgraded by Content Intelligence. Pin and operate them separately. The adapter does not claim a service version from an endpoint response. For an operator-managed RSSHub, configure the exact base hostname under `providers.rsshub.allow_hosts` and enumerate each permitted route in `allowed_routes`; source `route` must exactly match that list. The adapter requests `/healthz`, sends conditional feed headers, and uses the shared bounded RSS/Atom parser.

Crawl4AI uses its documented REST `/health` and `POST /crawl` API. Configure the exact service hostname under `providers.crawl4ai.allow_hosts`; set `network_isolation: true` only after the service is isolated from private networks by deployment policy. The adapter checks that the target is public before passing it to the crawler. This check cannot replace network isolation at the crawler host: configure egress restrictions there as well. Set `max_output_bytes` to bound the response.

For either provider, set `token_env` to the name of an environment variable, never to the token value. The CLI does not print provider request headers. Do not put credentials in source URLs. Provider failures are isolated to the source and are included in collection job reports; the native providers remain usable when an optional service is absent.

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

## Service checks and evidence limits

`ci doctor --probe --json` reports optional providers as `available`, `unavailable`, `not_probed`, or `unsupported`. A successful fixture test validates the adapter contract only; it is not evidence that a deployed service is available, correctly isolated, or compatible with a pinned release.

At the CI-NEXT-003 run, the environment had no `docker` or `agent-reach` executable, and no operator-provided RSSHub/Crawl4AI endpoint or credentials. Therefore live optional-service checks and deployment-version pinning are blocked. Install and pin these services through the deployment owner, then configure authorized endpoints and rerun `ci doctor --probe` plus a small permitted source collection. Do not treat the Crawl4AI `network_isolation` configuration flag as proof of actual network isolation.

Official API references used for the adapter contract:

- [RSSHub project and deployment documentation](https://github.com/DIYgod/RSSHub) and [RSSHub route documentation](https://docs.rsshub.app/).
- [Crawl4AI self-hosting and REST API](https://docs.crawl4ai.com/core/self-hosting/).
- [Agent-Reach documentation](https://github.com/Panniantong/Agent-Reach/blob/main/docs/README_en.md); this project does not install or execute it in this release.
