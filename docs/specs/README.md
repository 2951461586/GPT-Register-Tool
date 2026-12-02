# Boundary Specs Index

Machine-validated architecture boundary specs (`python scripts/spec_validate.py`).
Each spec maps a numbered boundary rule (`docs/rules/rule-NN-*.md`) to its owning
code path and the ADR(s) or sibling specs it depends on.

| Spec | Implements | Depends on |
| --- | --- | --- |
| [`01-transport-vs-registration-policy.md`](01-transport-vs-registration-policy.md) | `rule-01` | `adr-0009` |
| [`02-persistence-vs-vendor-protocol.md`](02-persistence-vs-vendor-protocol.md) | `rule-02` | `adr-0002` |
| [`03-provider-adapters.md`](03-provider-adapters.md) | `rule-03` | `adr-0001` |
| [`04-shared-contract-vs-concrete.md`](04-shared-contract-vs-concrete.md) | `rule-04` | `adr-0008` |
| [`05-command-adapters.md`](05-command-adapters.md) | `rule-12` | `adr-0003` |
| [`06-ipc-writer.md`](06-ipc-writer.md) | `rule-09` | `adr-0013` |
| [`07-proxy-string-authority.md`](07-proxy-string-authority.md) | `rule-13` | `adr-0011` |
| [`08-hub-private-surface.md`](08-hub-private-surface.md) | `rule-16` | `adr-0001` |
| [`09-registration-vs-payment-lane.md`](09-registration-vs-payment-lane.md) | `rule-22` | `adr-0009` |
| [`10-cross-lane-payment-primitive.md`](10-cross-lane-payment-primitive.md) | `rule-20` | `adr-0002` |
| [`11-paypal-layering.md`](11-paypal-layering.md) | `rule-05` | `adr-0012` |
| [`12-paypal-execution-vs-link-generation.md`](12-paypal-execution-vs-link-generation.md) | `rule-06` | `adr-0012`, `spec-11-paypal-layering` |
| [`13-liveness-single-owner.md`](13-liveness-single-owner.md) | `rule-07` | `adr-0002` |
| [`14-agent-identity-explicit-import.md`](14-agent-identity-explicit-import.md) | `rule-08` | `adr-0008` |
| [`15-progress-vs-concurrency.md`](15-progress-vs-concurrency.md) | `rule-11` | `adr-0005`, `adr-0006` |
| [`16-desktop-di-and-disposal.md`](16-desktop-di-and-disposal.md) | `rule-14` | `adr-0013` |
| [`17-cli-lazy-command-seams.md`](17-cli-lazy-command-seams.md) | `rule-15`, `rule-23` | `spec-05-command-adapters` |
| [`18-line-ending-uniformity.md`](18-line-ending-uniformity.md) | `rule-17` | `adr-0013` |
| [`19-watched-hub-ratchet-resolution.md`](19-watched-hub-ratchet-resolution.md) | `rule-18` | `spec-08-hub-private-surface` |
| [`20-duplicate-function-name-semantics.md`](20-duplicate-function-name-semantics.md) | `rule-19` | `adr-0011` |
| [`21-paypal-browser-vs-protocol-lane.md`](21-paypal-browser-vs-protocol-lane.md) | `rule-21` | `adr-0012`, `spec-11-paypal-layering` |
| [`22-early-command-dispatch-stop.md`](22-early-command-dispatch-stop.md) | `rule-24` | `spec-17-cli-lazy-command-seams` |
| [`23-desktop-incremental-account-refresh.md`](23-desktop-incremental-account-refresh.md) | `rule-25` | `spec-06-ipc-writer`, `spec-16-desktop-di-and-disposal` |
| [`24-broad-except-hygiene-budget.md`](24-broad-except-hygiene-budget.md) | `rule-26` | `adr-0009` |
