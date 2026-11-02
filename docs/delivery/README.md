# Local model delivery M1

This November 3, 2026 milestone adds a runnable local control service, HTTP
router, two CPU ONNX predictors and a persistent PostgreSQL database. It supports
evidence-gated shadow/canary/promotion, automatic rollback and restart recovery.

- [Run and stop the lab](local-lab.md)
- [Executed tests, retained failures and qualification limits](local-results.md)
- [Implementation and acceptance contract](../superpowers/plans/2026-11-03-local-delivery-m1.md)

The repository's root README and original publication inventory describe the
earlier offline milestone and retain its historical claims and hashes. Their
"Designed only" delivery status does not describe this new isolated lab. Their
recorded publication visibility is also historical; repository access is governed
by the current GitHub settings, which this update does not change.

The qualified lab uses synthetic model fixtures, loopback services, 30-second
observation windows and a bounded request burst. This is not a production
deployment, model-quality result, capacity SLO or Release CI attestation.

The existing Portfolio CI runs the Windows suite and bounded Linux publication
smoke. It does not provision the lab PostgreSQL database or opt into its E2E
cases; those integrations have separate local results. A green Portfolio CI must
not be presented as a remote rerun of the local delivery experiments.
