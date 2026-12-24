# PulseBoard release notes

This release is a reviewed, source-only deployment package for the uploaded PulseBoard application.

## Application and reliability fixes

- Fixed the new-workspace starter data so the initial high-priority task is assigned to the creator. New workspaces no longer begin with an artificial unassigned-work risk penalty.
- Record task-description changes in the activity timeline as well as persisting and broadcasting the updated task.
- Added explicit sign-in/sign-out flow coverage and assertions for the initial workspace health baseline.
- Corrected the test setup to disable Flask-Limiter through its initialized extension during tests; production route limits remain enabled.
- Pinned the full dependency set used by the reviewed build for repeatable installs.
- Hardened `.gitignore` and `.dockerignore` to exclude all `.env*` files from commits and container build contexts. The example environment file remains in the source ZIP for deployment setup.
- Extended CI to compile Python, parse Jinja templates, check JavaScript syntax, run the database migration and automated tests, and build the production Docker image.

- Enforced one task title per workspace, regardless of creator or assignee. Matching is case-insensitive and collapses repeated whitespace and Unicode compatibility variants.
- Added a database unique index so simultaneous create requests from different users cannot create duplicates; duplicate requests receive HTTP 409 and the existing task is left unchanged.
- Added migration `0002_unique_project_task_titles`: it backfills normalized title keys and consolidates existing duplicate rows into one canonical task while retaining the highest workflow progress/priority, freshest assignment, and most informative description.
- Task deletion is available to workspace owners, task creators, and the currently assigned user; other members remain blocked. The board UI now matches this permission rule.
- Added regression tests for cross-user/cross-assignee duplicates, case/whitespace normalization, project scoping, duplicate renames, and assigned-user deletion.

## Product features included

- Username/email + password registration and sign-in/out without SMTP or email verification.
- Removed SMTP configuration, mail delivery code, email-verification routes, and email-based password-reset routes/templates. Existing username/password authentication remains enabled. Password recovery must be handled through an administrator-controlled process because no email provider is configured.
- Workspace membership and expiring, rotatable invite codes.
- Kanban tasks with assignment, priority, status and activity timeline.
- Real-time updates, persisted team chat, typing indicators and online presence.
- Explainable Pulse Intelligence metrics and non-persistent assignment previews.
- In-workspace WebRTC meeting rooms with audio/video and screen sharing.
- PostgreSQL migrations, Redis-backed shared state/rate limits, Gunicorn and Caddy HTTPS deployment.

## Validation performed for this release

- Automated application tests: **19 passed** using the dependency sources bundled in the uploaded Windows environment, under the available Python 3.13 runtime. This is useful application-level coverage, but it is not a replacement for the documented Python 3.12 target environment.
- Fresh SQLite Alembic migration: passed; schema tables and revision were verified.
- Smoke flow against the migrated database: registration, dashboard, workspace and Pulse API returned successful responses.
- Python syntax compilation: passed.
- JavaScript syntax checks (`node --check`): passed for all static JavaScript files.
- Jinja parsing: all nine templates parsed successfully.
- Shell syntax checks and YAML parsing for the Compose and CI files: passed.
- Production environment validator: passed with temporary synthetic values; no real credentials were used.

A Docker image build, live PostgreSQL/Redis deployment, browser-based WebRTC/TURN behavior, HTTPS issuance, production load test and backup-restore drill could not be run in this environment. The CI workflow now includes a Docker build so it can be verified in a Docker-enabled runner.

## Required before public launch

- Set unique production secrets and real PostgreSQL, Redis, domain and HTTPS values in a private `.env` or secret manager.
- Use valid DNS and allow inbound TCP 80/443 at the VM/network firewall; never expose PostgreSQL, Redis or the app port publicly.
- Configure a TURN provider for reliable WebRTC across restrictive networks. Use short-lived, scoped TURN credentials.
- Test HTTPS registration and username/password sign-in, perform a database backup and restore drill, and complete the README's monitoring/security/load-test checklist.
