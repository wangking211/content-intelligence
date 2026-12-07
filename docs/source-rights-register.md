# Source rights register

`config/source-rights-register.yaml` is the operator-maintained source rights register. It is empty because CI-NEXT-010A has no source-owner approvals on record. Do not fill it with well-known/public URLs as a proxy for permission.

Before an operator enables a source, they must verify the publisher/owner's applicable terms and record the actual permission basis, approved operations, attribution, retention and rate limits. `enabled: true` requires a non-empty permission basis, approval reference, terms review timestamp and at least one allowed operation. New records must explicitly use `enabled: false` until that evidence exists. A public endpoint or catalogue entry is not itself a permission grant.

Allowed operations are `discover`, `fetch_metadata`, `store_metadata`, `fetch_body`, `store_body`, `quote` and `redistribute`. Body storage requires both `fetch_body` and `store_body`. Permission for one operation does not imply permission for another. Public availability alone does not establish fetch, storage, quotation or redistribution permission. `approval_expires_at` stops access when its time has passed, even if the register file has not changed. Credentials do not belong in this register; use local secret configuration and never put credentials in URLs.

Every entry used in a strict pilot should identify the actual source owner, approved endpoint/path and any allowed redirects, pagination or external-tool scope. The runtime's configured endpoint-prefix check cannot prove the scope of article links, a third-party adapter, subtitles or a redirect target; keep those access paths disabled until they are explicitly bounded and reviewed.

Validate changes locally with:

```powershell
python scripts/validate_source_rights_register.py
```

The schema rejects unrecognized fields, including credential fields. The validator also rejects URLs with user-info or credential-like query keys and reports field paths without echoing submitted values.
