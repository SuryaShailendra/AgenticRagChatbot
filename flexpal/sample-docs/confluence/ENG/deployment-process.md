---
title: Deployment process
access_roles: [engineering]
updated_at: 2026-11-12
space: ENG
---

# Deployment process

All services deploy through a **blue/green CodeDeploy pipeline**. There is no
manual path to production.

## Canary and rollback

A deploy shifts 10% of traffic to the new version for **five minutes**. It is
rolled back automatically if the canary error rate exceeds **1%**, or if p99
latency regresses by more than **50%** against the previous version.

## Deployment windows

The standard window is **09:00 to 16:00 UTC, Monday to Thursday**. Deploying
outside the window requires **two approvals** from the owning team plus one from
the duty manager.

Friday deploys are prohibited except for incident remediation.

## Database migrations

Migrations run as a separate step before the application deploy and must be
backward compatible for one release. A migration that cannot be rolled back
requires an architecture review before it is scheduled.
