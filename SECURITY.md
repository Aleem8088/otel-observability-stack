# Security

This is a local demo and learning stack. It is not meant to be deployed on a network as-is. Specifically:

- Every port is published on `127.0.0.1` only.
- Grafana's admin password defaults to `admin`, and anonymous users get Viewer. Set `GRAFANA_ADMIN_PASSWORD` if that matters to you.
- The Postgres password defaults to a local-only value. Override it with `POSTGRES_PASSWORD`.
- `/admin/faults` lets anyone who can reach a service break it on purpose. That is the point of it. It is turned off unless `FAULT_ADMIN_ENABLED=true`, which `docker-compose.yml` sets.
- Collector, Loki and Tempo run without TLS or auth inside the compose network.

## Reporting a vulnerability

If you find a security problem in the code here (not the intentional demo defaults above), please open a [private security advisory](https://github.com/Aleem8088/otel-observability-stack/security/advisories/new) rather than a public issue.
