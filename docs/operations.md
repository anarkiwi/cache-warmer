# Operations

Use `python -m cache_warmer.main --once` for an immediate run. It consumes
the current local date. Scheduled and manual runs share the same lock and
claim the date before starting. An interruption leaves that date claimed.
Inspect per-backend completion and success metrics after a run.

Set `demand_file` to an atomically replaced JSON report to restrict warming
to recent client activity. The report must be less than a day old. Supply
`timestamp` (Unix seconds), `proxpi` (artifact filename to request count),
`recent` (already attempted filenames), and `registry` (Docker Hub
repository:tag to request count). Optional `metrics` maps fixed metric names
to numbers. Never put URLs, credentials or client identifiers in metrics.
Without the report setting all cached combinations are considered.

Mount the Ubuntu and Raspberry Pi archive keyrings under their distribution
names in `/config/keyrings`. Debian keys come from the base image. Each
extra `<name>.<arch>.list` contains lines such as
`deb [signed-by=/config/keyrings/docker.gpg] http://download.docker.com/linux/debian trixie stable`.

The registry cache is read-only. Configure explicit `hot_tags` and a positive
`layer_budget_bytes` for platform layer prefetch. Quota exhaustion stops
the scan. Proxpi redirects are counted separately. Only files observed on
disk at the end of the scan count as warmed. A late background download
can remain unverified until the next traffic report.

## Windows Update

Point `windows_update.url` at a trusted HTTP cache that slices Microsoft
downloads into 1 MiB ranges and returns its cache status in `X-Cache`.
Set a positive `budget_bytes` for candidate slices per run. A hit still
consumes the candidate budget. Verification reads and upstream overhead
are outside this budget. The worker stops scheduling requests after
`timeout_seconds` (default 600).

With `demand_file`, add a `windows` array to the report. Each record contains
the lowercase `host`, query-free `path`, total byte `size` and `seen` list
of zero-based slice indexes. Supply successful client and warmer slices.
The worker fills the smallest outstanding downloads first, then the
shortest gaps, preserving report order on ties. Use `windows_update.seeds`
for independently verified payloads before client activity. Supply the same
fields and omit `seen`. Without a report only seeds are considered.

The supported targets are hash-named update packages on
`download.windowsupdate.com` or `dl.delivery.mp.microsoft.com` and its
subdomains, and streaming file UUIDs on those hosts. The slice downloader contacts
only the configured cache, rejects redirects and checks response lengths
and ranges. The `windows` backend counts new bytes only after a repeat
request returns the same bytes with a cache hit. Windows clients remain
responsible for update selection and signature verification.

Set `msrt_x64: true` under `windows_update` to check Microsoft Update Catalog
for the latest Windows 11 x64 Malicious Software Removal Tool (KB890830).
The worker queries the catalog over HTTPS, matches version, path and size,
and fetches all slices through the local cache if the package fits the budget.
The complete SHA-256 must match the catalog before the worker records it in
`msrt-x64.sha256` beside the state file. Each release is seeded once.
Delete that marker to seed it again after clearing the cache. The catalog
HTML can change. A lookup failure marks the backend failed and leaves the
budget available for demand-driven work.
