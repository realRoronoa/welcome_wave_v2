# Welcome Wave deployment and wallet status

Updated 10 December 2026. Source of truth: <https://github.com/realRoronoa/welcome_wave_v2>. Vultr target: <https://139-84-130-43.sslip.io/>.

## Shipped in source

- Squad huddles use scoped renewable Agora tokens, microphone publish, remote audio subscription, mute, heartbeat and cleanup.
- Annual leave and reimbursement allowances reset by calendar year with no carryover; cross-year leave is counted per year.
- New reimbursement claims and caps use INR/paise with Indian number grouping. Receipt parsing recognizes INR and Indian comma grouping. Foreign-currency receipts are held for review and cannot be submitted as INR without an INR receipt.
- Existing USD claims and policy caps stay unchanged, are shown as USD, excluded from INR totals, and exported with their original currency. The database migration keeps the old caps in a USD reference column when new INR limits are saved. Legacy USD claims cannot be approved or paid against INR limits.
- Earlier release fixes cover leave notice/buddy rules, approval rechecks, current caps, date edges, calendar escaping, runtime dependency advisories, and crawler routes.

## Verification

- Backend wallet/rollover/workplace regression suite: **20 passed**; Ruff passed.
- Frontend audio lifecycle tests: **6 passed**; TypeScript/build passed; runtime npm audit reported **0 vulnerabilities**.
- CI and deployment are required after pushing these changes so the migration and new frontend are checked together.

## Vultr deployment status

The public target responds over HTTPS. It currently serves an app through Caddy/nginx. SSH was attempted for `root`, `ubuntu` and `vultr`; each was rejected because this workspace has no authorized server key. Browser automation/control-panel access is unavailable. Therefore the current code is pushed to the requested GitHub repository, but it has **not yet been deployed to Vultr**. Do not infer the new INR wallet or huddle build is live until the reported commit is visible on the site.

To finish deployment, authorize a deploy key for this server or use the Vultr console to run the self-hosted release from `scripts/selfhost.sh release` in the existing app directory, preserving its private environment file and database volume. Then verify `/health/ready`, sign-in, the wallet migration and a new INR claim.

## External service checks not certified here

- SMTP is blocked on the previous Render free-tier deployment; the Vultr host needs its own provider check.
- LangSmith's previous live trace check failed. Google Calendar OAuth was configured without a connected organization account; Calendly signing key was absent.
- The real microphone call still needs browser microphone permission and a remote participant to certify end-to-end audio.
- Legal operator/contact/jurisdiction configuration and production backup restore/load checks require operator values or production access.
