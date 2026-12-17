---
title: claims-intake-service overview
access_roles: [engineering, support]
updated_at: 2026-11-04
owner: Claims Platform
space: ENG
---

# claims-intake-service overview

The claims-intake-service accepts first notice of loss (FNOL) submissions from
the policyholder portal and the broker API, validates them, and writes a claim
record to the claims ledger.

## Ownership

Owned by the **Claims Platform** team. The on-call rotation is
`claims-platform-oncall@example.com`. Escalation after 30 minutes goes to the
Claims Platform engineering manager.

## Service level objective

The SLO is **99.5% of FNOL submissions accepted within 3 seconds**, measured at
the p95 over a rolling 28-day window. The error budget is 3.6 hours per month.
Breaching two consecutive windows freezes feature work until the budget recovers.

## Throughput

The service sustains **1,400 submissions per minute** at steady state and has
been load tested to 4,000. Above 4,000 the ledger write becomes the bottleneck,
not the intake tier.

## Dependencies

- claims-ledger (Aurora PostgreSQL) — authoritative claim records
- document-store (S3) — uploaded photographs and PDFs
- fraud-scorer — synchronous risk score, 400 ms timeout, fails open

## Known failure modes

If fraud-scorer times out, intake proceeds and the claim is flagged
`risk_score_pending`. A nightly reconciliation job scores anything still
pending. This is deliberate: refusing a claim because a scoring service is slow
is worse than scoring it late.
