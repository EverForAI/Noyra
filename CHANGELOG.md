# Changelog

## Unreleased

- Preserve integrity validation for legacy root-maintenance upgrade records without
  treating the maintenance actor as a general management principal.

- Updated the development dependency lock from `filelock` 4.2.1 to 4.3.3 after the
  development dependency audit reported known advisories; runtime dependency locks are unchanged.

- Delivery read-side status derives from verified immutable receipts; settled outcomes
  no longer block lifecycle recovery, while ambiguous deliveries remain unretried and
  damaged receipts fail closed.

- Added bounded recovery and persisted fair scheduling for autonomous workflows,
  with separate source-check heartbeats and explanation of waits and clock status.
- Connected open research to bounded source trials and reading evidence, and linked
  intrinsic questions to goal governance and autonomous exploration without seed sources.
- Added self-reviewed autonomous writing, fixed-route contact and free help with
  participant-bound replies. With cognition enabled, autonomous expression defaults
  on without per-item human approval; public HTTPS reading stays open by default.
  Cognition itself remains opt-in, and economic automation has separate gates.
- Added validation of new public help summaries and durable, visible safety waits for
  existing requests; malformed inbound authentication values are rejected consistently.
- Applied the storage-readiness boundary to authenticated wallet-list reads and
  corrected communication classification in new consciousness frames without rewriting history.
- Wallet-automation summaries now include `execution_observation`. Failed execution
  reads return unknown (`null`) counts, and the management console distinguishes
  unread records from a verified empty result. Consumers should check observation
  status before using the counters. Healthy-response counter values are unchanged.
- Added bilingual sponsorship and acknowledgments pages linking to the official
  Noyra Afdian profile. Local regressions do not establish production rollout or
  external-platform acceptance.

- Unified the world-first positioning across Chinese/English introductions,
  research pages, citation/package metadata and related-work records.
  The claim concerns the combination of endogenous goals, non-command
  interaction and the capacity to hire human labor; see the dated
  positioning statement for Conway Automaton source evidence and scope.

- Added protected-file and systemd-credential sources for model, embedding,
  grouped model, and external wallet signer credentials; configuration examples
  keep inline API keys empty and document secret-free exports.
- Added HTTPS reverse-proxy deployment examples for the public site and admin console,
  operator-token rotation, per-client admin login throttling, secure session cookie support,
  and browser security response headers.
- Added bounded asynchronous runtime and training export jobs with status,
  cancellation, and authenticated download endpoints.
- Added independent embedding resource configuration with secret isolation.
- Added versioned `/api/v1` aliases, OpenAPI documentation, diagnostics, UTC
  budget reset visibility, and common-knowledge review/revocation views.
- Hardened legacy sparse-database migration and cold event payload restoration
  in runtime exports.
- Improved the Chinese management console with a configuration guide, resilient
  partial loading, clearer request errors, and model/search usage summaries.
- Added bounded wallet audit history and automatic payment limits that require
  positive per-order and daily caps; the optional recipient allowlist stays off
  by default and legacy caps no longer add hidden automatic-payment limits.
- Added configurable canonical and social metadata, crawler rules, a sitemap,
  and cache validation for public assets.

## preview-2026.09.07-r1

- Research source preview revision; Python package metadata remains `0.1.0`.
  This is not a stable or production release.
- Retain unresolved payment reservations, transaction identities and earlier
  attempt receipts across rejection, retry and restart; block ambiguous legacy
  histories and unknown-payment refunds.
- Share native-fee settlement freshness across native/token sends and retries.
- Bind file I/O to no-follow handles; revalidate the exact charged capability
  before and after reads without charging twice; support equivalent grant roots.
- Accept Windows 8.3 grant-root aliases without following junctions, rewriting
  stored authorization scopes, or granting directory creation above the root.
- Reject untrusted POSIX writable directory configurations. Dedicated-account
  isolation remains required; hostile same-UID actors are outside this boundary.
- Correct Windows training-export race-test path normalization without weakening
  its foreign-byte isolation assertion. Add regression and pressure coverage.
- Preserve the original preview/tag and sanitized public history; add updated
  file checksums, citation metadata and explicit release limitations.

## 0.1.0

- Initial continuity-first artificial-subject runtime release.
