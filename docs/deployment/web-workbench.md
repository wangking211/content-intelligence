# Local Web workbench deployment

## Install and run

The base package stays independent of Web dependencies. Install the extra only when the operator needs the browser workbench:

```powershell
python -m pip install "content-intelligence[web]"
ci serve --config C:\ci\config.yaml --host 127.0.0.1 --port 8765
```

Open `http://127.0.0.1:8765`. The server refuses non-loopback bind addresses. It has no wildcard CORS, checks the Host and Origin, requires a same-site CSRF token for mutations, caps request and download bodies, and serves only packaged static assets. The Web workbench does not accept filesystem paths, shell commands, provider base URLs, or credentials from browser visitors.

Run the single collection runner separately:

```powershell
ci run --config C:\ci\config.yaml
```

The Web process never starts a second runner. Collection and export requests are persisted atomically under `storage.root/jobs/requests`; they remain queued while the runner is offline. The runner reports a heartbeat in `jobs/runner.json`, and marks running requests interrupted after a process restart. Only queued jobs can be cancelled.

## Windows service example

An operator may create a Windows service using an approved service wrapper. Configure the service to run this command under the local collection account, with a fixed working directory and protected config file:

```text
Executable: C:\ci\.venv\Scripts\ci.exe
Arguments:  run --config C:\ci\config.yaml
Working directory: C:\ci
```

The Web server may be started independently with `serve --host 127.0.0.1`. This document does not install a wrapper or register a service.

## systemd example

An operator may adapt this unit for a dedicated local account and review filesystem permissions before enabling it:

```ini
[Unit]
Description=Content Intelligence collection runner
After=network-online.target

[Service]
Type=simple
User=content-intelligence
WorkingDirectory=/opt/content-intelligence
ExecStart=/opt/content-intelligence/.venv/bin/ci run --config /etc/content-intelligence/config.yaml
Restart=on-failure
RestartSec=10
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=strict
ReadWritePaths=/var/lib/content-intelligence

[Install]
WantedBy=multi-user.target
```

Run the optional Web process under the same operator account, bound to loopback. Remote access is outside the default release; do not expose the workbench through an unauthenticated proxy.

### Authenticated reverse proxy (explicit deployment mode)

When a deployment has an approved authentication layer at its reverse proxy, the service can accept one or more exact public Host names while the application listener remains loopback-only. The proxy must authenticate every path before forwarding, preserve the browser's Host and Origin unchanged, use TLS, and reach the loopback listener only through a same-host proxy. Enable Secure on the CSRF cookie for TLS termination:

```text
ci serve --config /etc/content-intelligence/config.yaml --host 127.0.0.1 --port 8765 \
  --allow-host content.mizhike.com --secure-cookies
```

`--allow-host` is an exact host allowlist, not authentication. It must only be used with an authenticated proxy and a loopback bind. Do not bind Uvicorn to a private or public interface to make the proxy reachable. Keep the collection runner as a separate service under the same restricted operator account.

### PostgreSQL storage

PostgreSQL is an optional storage backend for deployments that need a shared database. Install `content-intelligence[postgres,web]`, set `storage.mode: postgres`, and set `storage.dsn_env` to the name of an environment variable that contains the DSN. Do not put a DSN or password in YAML. The application creates only its own `items`, `dataset_items`, `checkpoints`, `change_outbox`, `content_assets`, and `schema_migrations` tables and the two read-only compatibility views in the dedicated database. Run the app as a database role limited to that database; do not reuse a platform or administrator role.

Use PostgreSQL-native backups (`pg_dump` plus a restore drill) for this mode. The local `ci backup` archive protects the configured data root and is not a PostgreSQL database backup. Keep the database backup schedule, retention, and restore evidence with the deployment operations record. PostgreSQL assets remain capped at 1 MiB each, matching SQLite; larger assets require Hybrid/File mode and local object files.
