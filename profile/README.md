# DigitalSoftDistribution

Shared building blocks for our repositories. Everything here is called by other repositories; nothing in it is a product.

## What is here

| Folder | What it is |
|---|---|
| `.github/workflows/ci-shared.yml` | type check, lint and tests |
| `.github/workflows/security-shared.yml` | secret scan, dependency audit, code scan |
| `.github/workflows/real-devices*.yml`, `real-devices*/` | pages on real phones and browsers |
| `.github/workflows/hallmark-shared.yml`, `hallmark/` | design checks |
| `actions/ci-scope/` | runs only what a change can affect |
| `tests/` | tests of the files above |

## For people and agents who work with us

Start with `AGENTS.md` of the repository you work in. It holds the rules for branches, checks, merges and releases.
The older reference text of this page is in our private infrastructure repository, `docs/ORG-WORKFLOW-2026-06.md`.
