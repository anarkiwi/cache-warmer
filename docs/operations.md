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
