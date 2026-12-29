# cache-warmer

Refresh APT indexes, Proxpi files, Docker Hub entries and Windows Update slices once
per local day. Expose the last run as Prometheus gauges on port 9817.

Build with `docker build -t cache-warmer .`. Mount [the configuration](config.yaml.example)
as `/config/config.yaml`, the cache directories read-only and a persistent,
writable directory at `/state`. Supply public archive keys under
`/config/keyrings` and use explicit `signed-by` for every extra repository.
See [operations](docs/operations.md) for the demand file and run semantics.
