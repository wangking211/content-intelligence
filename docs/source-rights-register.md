# Source rights register

`config/source-rights-register.yaml` is the operator-maintained source rights register. It is empty because CI-NEXT-010A has no source-owner approvals on record. Do not fill it with well-known/public URLs as a proxy for permission.

Before an operator enables a source, they must verify the publisher/owner's terms and document the actual permission basis, approved operations, attribution, retention and rate limits. `enabled: true` requires a non-empty permission basis, approval reference, terms review timestamp and at least one allowed operation. All new records must explicitly set `enabled: false` until that evidence exists.

Allowed operations are `discover`, `fetch_metadata`, `store_metadata`, `store_body`, `quote` and `redistribute`. Permission for one operation does not imply permission for another. Public availability alone does not establish fetch, storage, quotation or redistribution permission. Credentials do not belong in this register; use local secret configuration and never put credentials in URLs.

Validate changes locally with:

```powershell
python scripts/validate_source_rights_register.py
```

The schema rejects unrecognized fields, including credential fields. The validator also rejects URLs with user-info or credential-like query keys and reports field paths without echoing submitted values.
