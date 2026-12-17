---
title: Data retention and access policy
access_roles: [engineering, support, finance, leadership, default]
updated_at: 2026-07-01
---

# Data retention and access policy

## Retention periods

| Record type | Retention |
|---|---|
| Operational logs | 90 days |
| Claim files (closed) | 7 years from closure |
| Claim files (litigated) | 10 years from final judgment |
| Audit records | 7 years |
| Policyholder correspondence | 7 years |

Records beyond their window are deleted by a nightly job. Deletion is logged to
the audit trail, which is itself retained for seven years.

## Access

Access is granted by role. Engineering may read operational logs but not claim
files. Support may read claim files for accounts they are assigned. Finance may
read settlement and reserve figures. Leadership may read aggregate reports only.

## Legal hold

A legal hold suspends deletion for the records it names, overriding every
retention period above. Holds are placed by Legal and reviewed quarterly.
