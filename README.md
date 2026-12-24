# PulseBoard — production-oriented real-time collaboration platform

PulseBoard is a full-stack collaborative engineering workspace built with Flask, SQLAlchemy, Flask-Login, Flask-WTF, Flask-SocketIO, PostgreSQL and Redis.

This release fixes the previous demo's missing-template deployment confusion and improves account security, rate limiting, transactions, WebSocket presence, and production deployment. The supported production topology is Docker Compose with one Gunicorn threaded worker per app instance, PostgreSQL, Redis and Caddy HTTPS termination.

The downloadable release is intentionally source-only: local `.env` files, virtual environments, and SQLite runtime databases are excluded. Copy `.env.example` to `.env` only on the deployment server and protect it as a secret file.

## Product features

- Registration, sign in, sign out, email verification and password-reset links. Verification links require an explicit CSRF-protected confirmation POST, so link pre-fetches do not activate accounts.
- Passwords hashed with Werkzeug's scrypt method.
- Versioned login IDs: password reset revokes existing login and remember cookies; Socket.IO events revalidate the handshake token version so stale connections cannot keep posting after a password reset.
- Workspaces with high-entropy 12-character invitation codes that expire after seven days; owners can rotate/revoke them, with membership checks.
- Kanban: create, update, assign and delete tasks across four workflow states. Each workspace permits only one task per normalized title (case-insensitive, whitespace-normalized), regardless of creator or assignee. Duplicate create/rename requests return HTTP 409 and preserve the existing task.
- Atomic task/activity database writes.
- Real-time room-scoped task updates, saved team chat, typing indicators and online presence.
- Dedicated Pulse Intelligence page with explainable project-health metrics, team workload and non-persistent assignment simulations.
- In-workspace WebRTC meetings with signed expiring invite codes, audio/video, screen sharing and a six-person room limit. Media travels peer-to-peer; signaling is handled by the app.
- Redis-backed presence TTL, Socket.IO message queue and shared rate-limit storage.
- Authenticated REST API, readiness and health endpoints.
- CSRF protection for browser forms and JSON state-changing requests.
- Rate limits for account creation, login, invites and socket chat/typing.
- Security response headers, secure production cookies, trusted-host validation and reverse-proxy support.
- PostgreSQL migrations through Flask-Migrate/Alembic.
- Docker image runs as a non-root user; Caddy provides HTTPS.

## Important status distinction

This is a single-VM production-hardened deployment candidate, not a highly available multi-region service and not a claim of completed production acceptance. No application can be declared production-ready until it is configured, security-reviewed and load/restore-tested in its real environment. Before inviting real customers, configure a domain with valid DNS, TLS, SMTP credentials, durable PostgreSQL/Redis storage, backups, monitoring, and an operational incident/recovery process. This repository does not provide an external mail provider account or a registered domain.

## A. Local development

If the ZIP is in your Ubuntu home directory:

```bash
cd ~
python3 -m zipfile -e pulseboard_production_release.zip .
cd pulseboard_realtime
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
pip install -r requirements.txt
./start_dev.sh
```

Open `http://127.0.0.1:5000` locally. For a short Azure VM test only, start with `HOST=0.0.0.0 ./start_dev.sh`, allow TCP 5000 from your own IP, then stop this development server. Do not leave the Flask development server exposed publicly.

In development, SQLite is used and new accounts are marked email-verified so the demo can run without SMTP. Do not use this mode for production.

### Windows / VS Code PowerShell

1. Extract the ZIP and open the `pulseboard_realtime` folder in VS Code.
2. Open a PowerShell terminal in that folder.
3. Run:

```powershell
Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass
.\start_windows.ps1
```

The script creates `.venv`, installs dependencies, applies migrations, and starts the local app. Open `http://127.0.0.1:5000`. Stop it with `Ctrl+C`. The project requires Python 3.12 for this documented setup. The local database is created automatically under `instance/`.

## B. Production deployment on an Azure Ubuntu VM

### Requirements

- A DNS name, for example `app.yourdomain.com`, with an A record pointing to a **static** VM public IP. Any AAAA record must also point to this server or be removed until IPv6 is configured.
- Azure Network Security Group inbound rules for TCP 80 and 443 (UDP 443 is optional for HTTP/3). Keep SSH (22) restricted to your own IP. Do not expose application (8000), PostgreSQL (5432), or Redis (6379) ports publicly.
- Docker Engine and the Docker Compose plugin installed from the official Docker Ubuntu instructions: https://docs.docker.com/engine/install/ubuntu/
- Working SMTP credentials for verification and password-recovery mail.
- A TURN service (recommended) for reliable WebRTC calls when participants are behind restrictive NATs or firewalls. Public STUN servers are only a connectivity fallback, not a replacement for TURN.

After installing Docker, either run the deployment commands as a Docker-authorized administrator or add your deployment account to the `docker` group and sign out/in before continuing. Membership in the Docker group is effectively root-level access to the VM; only trusted administrators should have it.

### 1. Configure production secrets

Copy the example file:

```bash
cp .env.example .env
nano .env
```

Generate independent secrets:

```bash
openssl rand -hex 48
openssl rand -hex 32
openssl rand -hex 32
```

Use the outputs as `SECRET_KEY`, `POSTGRES_PASSWORD`, and `REDIS_PASSWORD`, respectively. Set `DOMAIN` and `APP_ORIGIN` to the exact public domain, and enter your SMTP host, username, password and sender. Do not use the sample values. If your SMTP password contains `$`, `#`, spaces or quotes, wrap the value in single quotes in `.env` so Compose treats it literally. Protect the file:

```bash
chmod 600 .env
```

`MAIL_FROM` can be a display-name address, for example `PulseBoard <no-reply@yourdomain.com>`. Configure the sender domain with your mail provider's SPF/DKIM/DMARC requirements.

### 2. Validate and deploy

```bash
./deploy_azure.sh
```

The script validates the production `.env` (including sample-value rejection), confirms DNS resolution, validates the Compose configuration, creates a verified pre-deployment database backup when an existing PostgreSQL service is running, builds the image, starts PostgreSQL and Redis, applies database migrations, then starts Gunicorn and Caddy. It performs an HTTPS readiness check before reporting success. Caddy obtains/renews HTTPS certificates when the domain resolves correctly and ports 80/443 are reachable.

Open:

```text
https://YOUR_DOMAIN
```

Do not browse to the VM IP over HTTP for production sign-in. The secure session cookie is enabled only for production HTTPS.

### 3. Verify services

```bash
docker compose ps
docker compose logs --tail=100 app
docker compose logs --tail=100 caddy
```

Check readiness from the VM:

```bash
curl -fsS https://YOUR_DOMAIN/api/ready
```

Expected JSON:

```json
{"status":"ready"}
```

Public health endpoint:

```bash
curl -fsS https://YOUR_DOMAIN/api/health
```

### 4. Back up the database

```bash
./backup_database.sh
```

Backups are gzip-verified, checksummed and retained locally for 14 days by default (`BACKUP_RETENTION_DAYS` can change this). To schedule the included daily 02:30 server-local backup, ensure your deployment account belongs to the Docker group, then run `sudo ./install_backup_timer.sh`; inspect it with `systemctl list-timers pulseboard-backup.timer` and `journalctl -u pulseboard-backup.service`. Copy backups off the VM to protected object storage and test restore procedures regularly. A backup stored only on the VM does not protect against VM or disk loss. For a restore drill, first create a separate empty test database with `docker compose exec -T postgres psql -U pulseboard -d postgres -c "CREATE DATABASE pulseboard_restore;"`, then stream the selected archive into it with `gzip -dc backups/FILE.sql.gz | docker compose exec -T postgres psql -v ON_ERROR_STOP=1 -U pulseboard -d pulseboard_restore`; never test restore against the live database.

### 5. Update the application

Keep a copy of the previous deployment and database backup. Replace the code with the reviewed new release, then:

```bash
docker compose build --pull
docker compose up -d
```

The container entrypoint runs `flask db upgrade` before starting Gunicorn. Application source is root-owned and read-only to the non-root runtime user. Review migration output and logs. Never delete `postgres_data` during an update.

## C. Real-time demonstration

1. Register Account A and open its Launchpad workspace.
2. Copy the 12-character invite code.
3. Open a private/incognito browser and register Account B.
4. Join Account A's workspace using the invitation code.
5. Keep both browsers on that same workspace.
6. Drag a task in browser A; browser B receives the task update without refreshing.
7. Send a chat message in either browser; it appears in both and is persisted in PostgreSQL.
8. Observe online presence, typing state and activity events.

## Live meetings and network requirements

Live meetings use browser WebRTC with a signed, workspace-scoped invite code that expires after eight hours. Each participant must be a workspace member and rooms are limited to six participants. The app handles signaling only; audio/video streams are peer-to-peer and are not recorded or stored by PulseBoard.

For reliable calls across different home, campus and corporate networks, configure `WEBRTC_ICE_SERVERS_JSON` with credentials from a TURN provider. This configuration is rendered into the meeting page and is visible to authenticated room participants. Use provider-generated, short-lived, scope-limited TURN credentials; never expose static administrative credentials, and never commit secrets to source control. Test calls between devices on different networks. The default public STUN fallback may work on simple networks but cannot guarantee connectivity through symmetric NATs or restrictive firewalls.

Camera, microphone and screen capture require a secure browser context: HTTPS in production or `localhost` for local development. The browser will prompt each participant for permission.

## REST API

Authenticated endpoints use the user's session. JSON mutations require the CSRF token in `X-CSRFToken`.

| Method | Endpoint | Purpose |
|---|---|---|
| GET | `/api/health` | Public process health |
| GET | `/api/ready` | Database and Redis readiness |
| GET | `/api/metrics` | Authenticated host CPU/RAM/disk metrics |
| GET | `/api/workspaces/<id>/tasks` | List project tasks |
| POST | `/api/workspaces/<id>/tasks` | Create a task |
| PATCH | `/api/tasks/<task_id>` | Update task fields |
| DELETE | `/api/tasks/<task_id>` | Delete a task as workspace owner, creator, or current assignee |
| GET | `/api/workspaces/<id>/messages` | Read recent chat history |

Create-task example:

```json
{
  "title": "Prepare release notes",
  "description": "Summarise the changes for the next release.",
  "priority": "high",
  "status": "in_progress",
  "assignee_id": 1
}
```

Allowed statuses: `backlog`, `in_progress`, `review`, `done`. Priorities: `low`, `medium`, `high`.

## Real-time and scaling model

- The browser establishes an authenticated Socket.IO connection and joins a room for its workspace. The Live meeting page reuses this connection for authenticated WebRTC signaling.
- The server checks membership before joining and re-checks it before messages, typing and presence heartbeats.
- Task changes are committed with their activity record in one database transaction before events are broadcast.
- Chat is persisted before room broadcast.
- Redis holds shared presence records with a TTL and is configured as the Socket.IO message queue.
- Gunicorn is intentionally configured with one worker per instance. Flask-SocketIO documents the threaded Gunicorn deployment and notes that multi-worker deployments require sticky sessions and a message queue. If you scale out, configure sticky sessions at the load balancer and keep Redis shared: https://flask-socketio.readthedocs.io/en/stable/deployment.html

## Database and migrations

- Development database: `instance/pulseboard-dev.db`.
- Production database: PostgreSQL, persisted in the `postgres_data` Docker volume.
- Initial schema migration: `migrations/versions/0001_initial.py`.
- Task-title deduplication migration: `migrations/versions/0002_unique_project_task_titles.py`. It consolidates pre-existing duplicates within each workspace before creating a unique index. The canonical row is the earliest task; migration retains the most advanced status, highest priority, freshest assignment/update timestamp, and most informative description from the duplicate group.
- Apply migrations with `flask --app app db upgrade` (the production entrypoint runs this automatically).
- Create future migrations after model changes with `flask --app app db migrate -m "describe change"`, review the generated file, commit it, then deploy.
- Back up before every production migration.

## Automated tests

Install dependencies, then run:

```bash
python -m unittest discover -s tests -v
```

Tests cover landing/health/readiness, registration, workspace access, CSRF rejection, task create/update validation, invalid control characters, task deletion authorization (including assigned users), project-wide duplicate-title rejection and migration consolidation, socket chat persistence, invite expiry/rotation, verification confirmation and password-reset token/session invalidation, and revocation of stale Socket.IO sessions. The CI pipeline also checks the initial database migration. GitHub Actions runs compile checks and the test suite on pushes and pull requests.

## Security and operational checklist before launch

- [ ] Domain A/AAAA records resolve to the VM; HTTPS certificate is valid.
- [ ] `SECRET_KEY` is unique, stable and stored outside source control.
- [ ] `.env` is mode 600 and excluded from backups shared outside the operations team.
- [ ] PostgreSQL and Redis have strong credentials and are not exposed to the internet.
- [ ] SMTP sender domain is authenticated; verification and reset emails are tested end to end.
- [ ] Only 80/443 and restricted SSH are allowed by the Azure NSG.
- [ ] Backups are copied off the VM and restore has been tested.
- [ ] Monitoring/alerts, log retention, dependency patching and vulnerability scanning are configured.
- [ ] Privacy notice, terms, data retention and incident response policy are published for real users.
- [ ] Load, security and accessibility tests are performed against the actual environment.

This codebase is a strong portfolio/interview platform and a deployable baseline; the checklist remains necessary before real customer production use.
