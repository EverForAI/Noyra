# Ubuntu 24/7 deployment

M9 packages Noyra as a long-running Python service with a local public dashboard, health endpoint,
graceful signal handling, persistent SQLite state, automatic restart, and a bounded autonomous
heartbeat. The service does not grant itself network, filesystem, publishing, messaging, or wallet
capabilities. Those grants remain operator-owned records.

## Host requirements

- Ubuntu 24.04 LTS or another currently supported Ubuntu release.
- Python 3.11 or 3.12 and `python3-venv` for systemd installation.
- A dedicated dm-crypt LUKS disk or volume for `/var/lib/noyra`, or the single-disk LUKS2 file
  container described below. A normal filesystem on an unencrypted block-device chain is rejected
  when the production at-rest policy is enabled.
- Outbound HTTPS access only to explicitly configured model and world-source hosts.
- An inbound firewall that does not expose port 8765 directly to the public internet.

Keep the service bound to `127.0.0.1`. A TLS reverse proxy such as Caddy or Nginx can publish the
public site at `/` and the creator management surface at `/admin` over a normal HTTPS URL. The
management surface uses the configured operator/admin token only at login, then keeps an in-memory
HttpOnly session with a CSRF token for writes. Sessions expire and are invalidated on service
restart. Set `NOYRA_ADMIN_SESSION_COOKIE_SECURE=true` whenever browsers reach the service through
HTTPS. The login endpoint has a separate per-client failure limit, and the service sends browser
security headers. The `/admin` path is protected by authentication, not by an IP allowlist, so it
works from phones and changing networks. The public site deliberately exposes only public state,
public diary entries, redacted behavior logs, and interactions sent on a `public:*` channel. Incoming
messages and private outgoing messages are never returned by the public API.

For a production reverse proxy, trust only the proxy's address in `NOYRA_TRUSTED_PROXY_CIDRS` and
forward `Host`, `X-Forwarded-For`, and `X-Forwarded-Proto`. Do not expose port 8765 directly. A
minimal Caddy configuration is:

```caddyfile
archive.example.com {
    reverse_proxy 127.0.0.1:8765
}
```

The repository also includes ready-to-edit examples at
`deploy/caddy/noyra.Caddyfile.example` and `deploy/nginx/noyra.conf.example`.
After DNS points at the server, copy the Caddy example into Caddy's configuration
directory and replace `archive.example.com` with the real hostname. Set these
values in `/etc/noyra/noyra.env` before restarting:

```dotenv
NOYRA_PUBLIC_SITE_URL=https://archive.example.com
NOYRA_TRUSTED_PROXY_CIDRS=127.0.0.1/32,::1/128
NOYRA_ADMIN_SESSION_COOKIE_SECURE=true
```

You may use one hostname for both surfaces, or use separate origins such as
`https://archive.example.com/` for the public archive and
`https://admin.example.com/admin.html` for management. Both are reachable from a
phone or computer. The management console still requires the operator token; its
session expires according to `NOYRA_ADMIN_SESSION_TTL_SECONDS` and every write
requires a CSRF token. The proxy examples include both origins and the complete
loopback, trusted-proxy, and secure-cookie settings.

### HTTP log privacy

Noyra access logs contain only a fixed event, an allowlisted method, a route
template (dynamic IDs omitted), and a numeric status. Queries, headers, bodies,
unknown paths and raw protocol errors are never log fields. This also applies
to failed/unauthorized requests and webhook paths.

Include the entire nginx example inside the `http` context, for example as
`/etc/nginx/conf.d/noyra.conf`. Its `map` and `log_format` directives do not
belong inside a `server` block. Both HTTP and HTTPS servers explicitly use
`noyra_privacy`: method, status and duration only. Do not replace it with
`combined`, or append `$request`, `$request_uri`, `$uri`, `$args`, headers or
upstream payloads. Redirects still preserve their original target, but logging
does not. nginx cannot field-filter its error records, which can include the
raw target; these two servers therefore send their raw error logs to
`/dev/null`. Use their safe access status/timing and Noyra's route/error events
for request diagnostics. Global startup/configuration error logs are unchanged.

Before applying a proxy change, back up its configuration, run `nginx -t`
(or `caddy validate` for Caddy), and check an isolated private-search and
malformed-request sample in **all** active log destinations. The Caddy example
and generated setup do not enable access logging; do not add unfiltered
access/debug/request dumps. Existing host-wide proxy error/debug logs,
default virtual hosts, CDN/tunnel logs, tracing and forwarding agents need
their own review: updating a repository example does not modify their running
configuration. Log retention/reader permissions and historical logs must be
reviewed separately; this fix neither deletes old logs nor rotates credentials.

The optional root-owned `NOYRA_OPERATOR_TOKEN_FILE` keeps the active operator token out of the
environment file. Rotate it on the server with `sudo scripts/rotate-operator-token.sh`; the script
atomically replaces the token, updates the environment file, restarts Noyra, and verifies that the
service is active. Store the new token in a password manager before closing the current session.

### Migration target and recovery checklist

The Ubuntu installer publishes the migration agent and root runner as a single
rollbackable component set. A fresh host keeps the agent disabled because no
`/etc/noyra/migration/identity.json` exists. Upgrades preserve the agent's
enabled and active state and restore the previous files if readiness fails.

Before registering a standby target, verify all of the following:

1. The standby uses an encrypted volume and the same compatible release.
2. Its identity file is a root:noyra regular file with mode `0640`; the private
   Ed25519/X25519 keys is never placed in the source database or ordinary environment
   file.
3. The target agent is reachable only through its authenticated loopback or
   mutually authenticated proxy channel and has a private data root.
4. The target is enrolled, challenge-attested, and added to the subject's
   migration allowlist. Revoke it immediately if its generation, release, or
   health report changes.
5. A verified encrypted backup and the backup key generation needed to restore
   it are available on the target before emergency recovery is enabled.

Use manual approval for the first rehearsal. The recovery request must carry
the task id, standby target, backup id, source failure evidence, manifest,
restore, and health digests, plus the target's signature over all of them. A
repeated signed request is idempotent. The source will not acquire a second
active epoch, and a stale source remains fenced after restart. If target health
or integrity validation fails, leave migration disabled, revoke the target,
and use the normal encrypted backup restore and rollback procedure.

External signer/KMS rebinding is the production wallet default. Local-wallet
transfer is available only after the migration policy's separate high-risk
confirmation and a one-time approval bound to the exact wallet address and
task. Never copy `noyra.env`, wallet keystores, provider API keys, or operator
tokens into migration artifacts. A disposable two-host encrypted restore and
rollback rehearsal with recorded epoch and health evidence is required before
changing approval mode to `policy_auto`.

If a reverse proxy fronts the public site, set `NOYRA_TRUSTED_PROXY_CIDRS` to the smallest network
that contains only that proxy (for a same-host proxy, normally `127.0.0.1/32` and/or `::1/128`).
Noyra ignores `X-Forwarded-For` from every other peer. Leaving this setting empty is safe for an
SSH tunnel, but behind a reverse proxy it intentionally places all visitors in the proxy's shared
rate-limit bucket. Never enter a broad client or internet CIDR: that would let clients spoof the
source identity used by public-post and CAPTCHA abuse controls. Default routes (`0.0.0.0/0` and
`::/0`) are rejected. Forwarded chains, including repeated list-valued header fields, are bounded
and parsed from the trusted proxy backwards; malformed or oversized chains fall back to the socket
peer. The operator-authenticated `/api/v1/admin/readiness` response reports the loaded proxy CIDRs
and forwarding mode under `client_ip_resolution`; it describes configuration, not a live proxy
connection. The public `/health/ready` response does not expose this information.

Strict migration review is separate from the default self-attested workflow. If
`NOYRA_MIGRATION_REQUIRE_INDEPENDENT_REVIEW=true`, Noyra requires a proxy HMAC
key of at least 32 bytes in the root-managed
`NOYRA_MIGRATION_PROXY_PRINCIPAL_HMAC_KEY_FILE` (or a systemd credential). An
authentication middleware must first verify the user's identity, discard any
incoming `X-Noyra-Authenticated-Principal`, `X-Noyra-Principal-Timestamp`, and
`X-Noyra-Principal-Signature` headers, then set the principal and current Unix
timestamp and sign this UTF-8 text with HMAC-SHA256:

```text
noyra-authenticated-principal/v1
<principal>
<timestamp>
<METHOD>
<path-and-query>
```

The fields above are separated by single newline bytes.

Send the lowercase hex digest as `X-Noyra-Principal-Signature`. Noyra accepts
the assertion only from a configured trusted proxy and only within 60 seconds.
The stock Nginx and Caddy examples strip these headers; they do not authenticate
users or issue principal assertions. This proves that the configured identity
middleware signed the assertion and that two approval subjects differ. It does
not prove two natural persons if the identity provider lets one person create
or control multiple accounts.

Protocol v1 remains available for compatibility unless
`NOYRA_MIGRATION_REQUIRE_REQUEST_BOUND_PRINCIPAL=true` is enabled. To upgrade
without interrupting approvals, test the v2 proxy and runtime together in staging.
Keep the production proxy on v1 while the flag is false. Pause approvals for the
cutover and switch both the proxy to v2 and the runtime flag to true before
resuming. When enabled, v2 is required for every HTTP approval, including manual
approvals and retries that return an existing task. Existing verified independent
reviews retain their original provenance and still count in dual review.

The v2 proxy must discard incoming `X-Noyra-Authenticated-Principal` and
`X-Noyra-Principal-*` headers before authenticating the user. Use a distinct HMAC
key for each Noyra deployment. Forward the exact bounded request body, compute
its lowercase SHA-256, and issue an unpredictable URL-safe nonce of at least
128 bits for each approval attempt. On retry, retain the business idempotency
key and obtain a fresh assertion, even after a business-level rejection.

Add these headers to the authenticated approval request:

```text
X-Noyra-Principal-Version: 2
X-Noyra-Authenticated-Principal: <principal>
X-Noyra-Principal-Timestamp: <current-unix-seconds>
X-Noyra-Principal-Nonce: <fresh-url-safe-random-value>
X-Noyra-Principal-Body-SHA256: <lowercase-sha256-of-exact-body-bytes>
X-Noyra-Principal-Signature: <lowercase-hex-hmac-sha256>
```

The v2 HMAC key signs this UTF-8 message, with fields separated by single newline
bytes and no final newline:

```text
noyra-authenticated-principal/v2
<principal>
<timestamp>
<METHOD>
<exact-request-target-path-and-query>
<body-sha256>
<nonce>
```

The request target is the exact HTTP path and query received by Noyra before its
`/api/v1` route alias normalization; the body digest is over the exact raw bytes
forwarded to Noyra, not re-serialized JSON. The HMAC covers the authenticated
principal, timestamp, method, target and body digest. Noyra accepts requests only
from configured trusted proxy addresses and within 60 seconds, then durably
consumes the nonce once. Replays receive a conflict and cannot add another review.
Only digests of the nonce, principal and signed request are retained in the
append-only migration audit; the raw nonce, account name and request body are not
copied to that assertion-consumption record. V2 is an identity assertion, not a
replacement for the existing operator Bearer/session authorization. The stock
Nginx and Caddy examples only strip these headers; they do not implement identity
verification or v2 signing.

Public submissions always enter moderation first. The default limit is 10 posts per client bucket
per hour, with independent CAPTCHA issuance, global issuance, pending-queue, content-byte, row-count,
and free-disk backstops. Configure the exposed limits in `/admin` under Runtime Guardrails; the
environment values are initialization defaults. CAPTCHA is a human-friction layer, not the sole
security boundary. See `docs/implementation/m45-public-post-moderation.md` for the trust and proxy
model before publishing the site.

The installer provisions `/var/lib/noyra/secrets/public-post-ip-hash.key` once with service-account
ownership and mode `0600`. Keep this key stable across upgrades and include it in the encrypted
backup. It makes client rate-limit buckets and CAPTCHA ownership survive a service restart. If you
choose a custom `NOYRA_PUBLIC_HASH_KEY_FILE`, provision a private file containing at least 32 bytes
before running the production preflight. Replacing the key deliberately invalidates old client
buckets and outstanding CAPTCHA ownership; do not rotate it as routine maintenance.

## Unified setup command

After the release is installed, use the setup command for a supported local,
public HTTPS, or Cloudflare Tunnel entry point. It keeps Noyra on
`127.0.0.1:8765` and validates the requested host settings before changing the
machine. Run the matching dry run first:

```bash
sudo noyra setup --mode local --dry-run
sudo noyra setup --mode local

sudo noyra setup --mode public \
  --public-domain archive.example.com \
  --admin-domain admin.example.com \
  --dry-run
sudo noyra setup --mode public \
  --public-domain archive.example.com \
  --admin-domain admin.example.com

sudo noyra setup --mode cloudflare \
  --public-domain archive.example.com \
  --admin-domain admin.example.com \
  --tunnel-token-file /etc/noyra/credentials/cloudflare-tunnel-token \
  --dry-run
sudo noyra setup --mode cloudflare \
  --public-domain archive.example.com \
  --admin-domain admin.example.com \
  --tunnel-token-file /etc/noyra/credentials/cloudflare-tunnel-token
```

Public mode requires DNS A/AAAA records for both names and ports 80/443 open to
Caddy. Cloudflare mode requires the same hostnames to be configured as Tunnel
Public Hostnames in the Cloudflare dashboard, targeting
`http://127.0.0.1:8765`. Enter credentials through root-owned protected files or
the command's hidden prompt; never place tokens in command history or
`noyra.env`. The setup flow writes a rollback backup and restores prior service
state if readiness checks fail. Use an SSH loopback tunnel as a fallback while
repairing DNS or the proxy:

```bash
ssh -N -L 8765:127.0.0.1:8765 operator@server.example.com
```

See [`setup-modes.md`](setup-modes.md) for prerequisites, Cloudflare token
handling, rollback details, and the manual Nginx/Caddy path.

## Single-disk encrypted storage

When a second data disk is not practical, the supported personal-deployment option is a LUKS2
container file on the existing system filesystem. It gives the Noyra data tree an explicit encrypted
boundary without changing the runtime or formatting the host disk. The default container is a
10 GiB sparse file at `/var/lib/noyra-data.img`; its logical size is a hard upper bound, while the
backing filesystem consumes blocks as data is written. Leave at least 2 GB free outside the
container for upgrades and operating-system recovery.

Initialize it before the first service start, as root:

```bash
cd /path/to/Noyra
sudo bash ./scripts/setup-ubuntu-single-disk-storage.sh --size 10G
sudo ./scripts/install-ubuntu.sh --profile base
```

The initializer is deliberately separate from the installer. It refuses to overwrite an existing
image, non-empty mount point, active mapper, or existing helper/configuration path. It asks
`cryptsetup` for the passphrase interactively and never writes that passphrase to disk. The runtime
checks the configured storage contract before opening SQLite, so a missing encrypted mount fails
closed instead of falling back to an empty directory.
`--dry-run` performs only read-only validation; `--yes` skips only the explicit `CREATE` confirmation,
not the passphrase prompt.

After each reboot, unlock the container over an SSH session before using the service:

```bash
sudo /usr/local/sbin/noyra-storage-unlock
```

When the configured LUKS image is locked, systemd's read-only `storage-check`
preflight prevents Noyra and data-mutating recovery/maintenance units from touching
the empty mount-point directory. The target-activation recovery prerequisite is
checked before Noyra starts; after a successful unlock, the helper mounts the
verified mapper and explicitly starts Noyra. There is no plaintext-directory
fallback or unattended retry while the passphrase remains unavailable. The
recovery runner also checks storage before creating its control lock or state
folders, so a boot-time recovery job cannot write below an unmounted mount point.

For maintenance, stop the service and lock the container with:

```bash
sudo /usr/local/sbin/noyra-storage-unlock --lock
```

This mode intentionally does not implement unattended boot unlock. Do not put the LUKS passphrase
in `/etc`, a shell command, an environment file, or the same server. A single-disk container does
not protect against disk loss, filesystem corruption, or a root compromise; losing the passphrase
means losing access to the container. Keep a separately stored encrypted backup and record a
restore procedure before production use. Monitor both the container quota and free space on the
system filesystem.

## Systemd installation

Install OS packages and run the repository installer as root:

```bash
sudo apt-get update
sudo apt-get install -y python3 python3-venv
cd /path/to/Noyra
sudo ./scripts/install-ubuntu.sh
sudoedit /etc/noyra/noyra.env
sudo systemctl enable --now noyra
```

For a public archive served through your HTTPS reverse proxy, set the optional
`NOYRA_PUBLIC_SITE_URL` value in `/etc/noyra/noyra.env` to the site's origin,
for example `https://archive.example.com` (no path or trailing route), then
restart Noyra. The public page uses that origin for canonical and social-share
metadata and publishes `/robots.txt` and `/sitemap.xml`. Leave it empty for a
private or tunnel-only installation; the sitemap stays unpublished in that mode.

The installer creates `/var/lib/noyra` as `noyra:noyra` mode `0700`, installs a separate backup
keyring at `/etc/noyra/backup-keyring.json` as `root:noyra` mode `0640`, and enables
`NOYRA_AT_REST_MODE=required`. It does not format or encrypt a disk. With an ordinary system-disk
directory, the installer can start Noyra directly; the at-rest guard still requires the configured
encrypted-volume contract in production. When `/etc/noyra/storage.conf` exists, it identifies the
single-disk encrypted container and the runtime refuses to use the unmounted path. For a dedicated
LUKS volume, mount the intended device at `/var/lib/noyra` and verify the device-mapper chain with
`findmnt`, `lsblk`, and `cryptsetup status`. The runtime independently walks the Linux sysfs block-device
ancestry and fails before database creation when it cannot find a `CRYPT-LUKS` mapping.

Generate secrets on the server instead of moving them through chat or source control:

```bash
python3 -c 'import secrets; print(secrets.token_urlsafe(48))'
python3 -c 'import hashlib; print(hashlib.sha256(b"operator-recorded-genesis").hexdigest())'
```

Set separate `NOYRA_READ_TOKEN`, `NOYRA_OPERATOR_TOKEN`, `NOYRA_EXPORT_TOKEN` and an offline
`NOYRA_BREAK_GLASS_TOKEN`, each at least 32 random characters. The legacy `NOYRA_ADMIN_TOKEN`
remains a compatibility all-access token and should be empty in new deployments. Set
`NOYRA_GENESIS_HASH` once and keep a secure record of it. Changing the subject id or genesis hash
does not migrate an existing identity.

Read the [management role matrix](../security/management-roles.md) before distributing
credentials. The export token also grants management reads, including private data;
it is not a third-party link for one file. Operator and export permissions are separate:
an operator bearer cannot export, and an export bearer cannot change operator settings.
Break-glass is an offline emergency bearer and cannot create a browser session.
Operator/admin browser sessions grant read/operator access with CSRF checks for writes;
export routes still require an export-capable bearer, even after an admin login.

Generate a 32-byte archive key outside SQLite and back it up separately:

```bash
python3 -c 'import base64,secrets; print(base64.urlsafe_b64encode(secrets.token_bytes(32)).decode())'
```

Set it as `NOYRA_ARCHIVE_ENCRYPTION_KEY`. Cold event payload segments are encrypted before local
or cloud archival; without this key the runtime deliberately refuses to read archived payloads.
`NOYRA_EVENT_PAYLOAD_RETENTION_DAYS` defaults to 90.

Keep provider credentials outside ordinary environment/configuration exports. On Ubuntu, create a
root-owned service-readable directory and one file per key:

```bash
sudo install -d -o root -g noyra -m 0750 /etc/noyra/credentials
sudo install -o root -g noyra -m 0640 /dev/null /etc/noyra/credentials/model-api-key
sudoedit /etc/noyra/credentials/model-api-key
```

Set `NOYRA_MODEL_API_KEY_FILE=/etc/noyra/credentials/model-api-key` and leave
`NOYRA_MODEL_API_KEY` empty. Embedding keys use `NOYRA_EMBEDDING_API_KEY_FILE` in the same way.
For grouped model resources, use `NOYRA_ECONOMY_MODEL_GROUPS_FILE` or
`NOYRA_DEEP_MODEL_GROUPS_FILE` to point at a protected JSON file. Its groups can refer to
individual key files with `api_key_files`; inline `api_keys` remain supported for development but
should not be used in production configuration. The search-provider and dashboard-managed model
keys are written by the authenticated API directly into private files beneath
`/var/lib/noyra/secrets/`, not into SQLite.

The reasoning capability review date is not an API key expiration date. Each
verified effort is tracked separately for the same subject, provider endpoint,
and model. In the seven days before its 60-day review date, a new successful
model call using that exact effort refreshes the evidence under the normal
call budget. There are no scheduled extra provider requests. An existing
resource can continue for another seven days if the date passes without a
successful revalidation. After that grace period, an existing resource whose
last evidence only expired by time may revalidate on its next real, normally
budgeted call. An expired resource group gets one attempt per task, without
rotating its keys. This is not an extra probe. Only a successful response refreshes
the evidence; failed and cached calls do not. A provider rejection remains
blocked, and an unknown outcome stays quarantined under its original request
identity. New configurations still require fresh evidence.

Upgrading does not rewrite existing review dates. A previously recorded
30-day observation rolls over to the 60-day cycle on its next successful
revalidation. Idle resources do not renew on their own.

The management page shows when revalidation is due, in grace, or expired.
When no real task is available to trigger revalidation, or after the provider
explicitly rejects the reasoning parameter, **Test connection** on the saved
resource remains the explicit recovery path. It uses the existing key for a
single budgeted request and never lowers the effort automatically.

Systemd credentials can provide the same values from a private per-service credential directory.
Copy `deploy/systemd/noyra-credentials.conf.example` to a systemd drop-in, install each source file
with root-only permissions, then set the corresponding `*_CREDENTIAL` variable (for example,
`NOYRA_MODEL_API_KEY_CREDENTIAL=model-api-key`) and clear its `*_FILE` variable. Noyra reads only
the credential name from the environment; systemd supplies its contents through
`CREDENTIALS_DIRECTORY`. File and systemd credential sources cannot both be set for one value.

The separate wallet signer reads its three systemd credentials directly. When replacing an
older unit that copied credentials into the signer state directory, update the code and unit
together and follow [the signer credential migration procedure](signer-credentials.md).

Native production hosts use `NOYRA_STORAGE_PROFILE=recovery_capable` by default. This profile
requires the configured backup root to be usable before the service starts, so runtime readiness
cannot hide a missing restore and upgrade safeguard. A deliberate system-disk runtime-only
deployment may set `NOYRA_STORAGE_PROFILE=runtime_only`; its readiness payload remains degraded
for backup capability and maintenance commands still fail closed.

Provider keys are never returned by normal configuration endpoints. Runtime and training exports
contain only non-secret configuration metadata and redacted diagnostics; the server-side secret
files are not included. Back up secret files separately using an encrypted, access-controlled
backup process. Legacy inline `NOYRA_MODEL_API_KEY` and `NOYRA_EMBEDDING_API_KEY` values remain a
compatibility fallback, so clear them after moving existing deployments to protected files.

After a successful native Ubuntu install, the installer writes a secret-free recovery manifest at
`/etc/noyra/recovery-manifest.json` with mode `0600`. It records the active release and schema,
storage mode, and the paths and metadata for the backup keyring, credential directory, server
identity, database, and latest backup. It never contains credential contents, keys, tokens, or
database rows. Preserve the manifest together with the protected files before an operating-system
reinstall; it is a checklist of what must be restored, not a replacement for the encrypted backup
or keyring.

Autonomous cognition is disabled by default. Before enabling it, configure the remote model budget
and a compact JSON array of HTTPS sources. Environment files require the JSON to stay on one line:

```ini
NOYRA_COGNITION_ENABLED=true
NOYRA_WORLD_SOURCES_JSON=[{"name":"World RSS","url":"https://example.com/world.xml","source_type":"rss","trust_score":0.5}]
NOYRA_WEB_READ_PUBLIC_BY_DEFAULT=true
```

Replace the example URL with sources you have selected and reviewed. Configured sources remain
required to start cognition. With `NOYRA_WEB_READ_PUBLIC_BY_DEFAULT=true` (the default), Noyra
creates a managed capability for public HTTPS reads, so it can research and activate new public
sources without a host-by-host approval step. The source registry and safe reader still enforce
canonical HTTPS URLs, public-address checks, response limits, auditing, and trust/status checks.
Set the option to `false` in a high-assurance deployment to constrain that managed grant to the
configured world-source hosts. Set daily call, token, and cost limits before enabling cognition.

Autonomous research limits can be tuned independently:

```ini
NOYRA_RESEARCH_INTERVAL_SECONDS=7200
NOYRA_MAX_RESEARCH_MODEL_CALLS_PER_DAY=6
NOYRA_MAX_RESEARCH_CONTEXT_CHARS=36000
NOYRA_MAX_SEARCH_ROUNDS_PER_RUN=2
NOYRA_MAX_SEARCH_RESULTS_PER_ROUND=8
NOYRA_MAX_DISCOVERED_SOURCES_PER_RUN=4
NOYRA_MAX_BROWSER_SEARCHES_PER_HOUR=12
NOYRA_OUTCOME_EVALUATION_INTERVAL_SECONDS=60
NOYRA_MAX_GOAL_PROGRESS_DELTA_PER_OUTCOME=0.05
NOYRA_MAX_EPISTEMIC_REVIEW_MODEL_CALLS_PER_DAY=4
NOYRA_MAX_BELIEF_CONFIDENCE_DELTA=0.15
NOYRA_DEVELOPER_LOG_EXPORT_ENABLED=true
# Opt-in only: reuse in-process planning metadata across rounds. Full validation
# and all receipts remain mandatory. Restarting discards the cached plan.
NOYRA_INCREMENTAL_MEMORY_PLANNING=false
# Requires incremental planning. Only a dedicated LUKS data mount with private
# directories is eligible. Otherwise use bounded RAM, never system temp files.
NOYRA_PROTECTED_MEMORY_PAGES=false
# Opt in only if read-only scheduling checks between full rounds are acceptable.
# Requires incremental planning. Off preserves the original receipt cadence.
NOYRA_COOPERATIVE_MEMORY_MAINTENANCE=false
# Experimental; requires incremental planning and schema 128.
NOYRA_DELTA_MEMORY_RECEIPTS=false
# Experimental WAL contention optimization; requires incremental planning.
NOYRA_FENCED_MEMORY_WRITES=false
# Opt-in resource limits. Read-only slicing also requires cooperative + fenced.
NOYRA_BUDGETED_MEMORY_MAINTENANCE=false
NOYRA_MEMORY_CONSOLIDATION_INTERVAL_SECONDS=86400
NOYRA_MEMORY_STALE_AFTER_DAYS=30
NOYRA_MEMORY_ARCHIVE_AFTER_DAYS=180
NOYRA_MINIMUM_ACTIVE_MEMORIES=24
NOYRA_SOCIAL_REVIEW_INTERVAL_SECONDS=21600
NOYRA_MAX_SOCIAL_MODEL_CALLS_PER_DAY=4
NOYRA_MAX_SOCIAL_CONTEXT_CHARS=32000
NOYRA_SELF_MODEL_REVIEW_INTERVAL_SECONDS=86400
NOYRA_MAX_SELF_MODEL_CALLS_PER_DAY=2
NOYRA_MAX_SELF_MODEL_CONTEXT_CHARS=48000
NOYRA_THOUGHT_INTERVAL_SECONDS=1800
NOYRA_MAX_THOUGHT_MODEL_CALLS_PER_DAY=8
NOYRA_MAX_THOUGHT_CONTEXT_CHARS=32000
NOYRA_MAX_THOUGHT_NO_CHANGE_STREAK=3
NOYRA_THOUGHT_COOLDOWN_SECONDS=21600
NOYRA_MAX_THOUGHT_GOALS_PER_DAY=1
NOYRA_METACOGNITIVE_SLEEP_THRESHOLD=0.82
NOYRA_METACOGNITIVE_SLEEP_SECONDS=3600
NOYRA_METACOGNITIVE_FIXATION_PENALTY=0.2
NOYRA_METACOGNITIVE_PENDING_TIMEOUT_SECONDS=1800
NOYRA_MOTIVATION_REVIEW_INTERVAL_SECONDS=172800
NOYRA_MAX_MOTIVATION_MODEL_CALLS_PER_DAY=1
NOYRA_MAX_MOTIVATION_CONTEXT_CHARS=56000
NOYRA_MAX_VALUE_WEIGHT_DELTA=0.15
NOYRA_MINIMUM_MISSION_VALUE_COUNT=2
NOYRA_MINIMUM_MISSION_SLEEP_COUNT=2
NOYRA_MINIMUM_MISSION_ADOPTION_SLEEP_COUNT=5
```

Configure Brave, Bing, Tavily, or Serper credentials after startup through the authenticated
dashboard. Keys are stored under `/var/lib/noyra/secrets/search`, not in the systemd environment or
SQLite. Back up the whole `/var/lib/noyra` tree so the database and secret references remain
consistent, and use encrypted storage when disk access is in the threat model.

The configured remote provider receives the bounded observation text, source metadata, current
affect labels, and goal summaries needed for world cognition. When interaction cognition is
enabled, it may also receive one current human invitation inside an untrusted-data boundary so it
can decide whether to engage. During reflective sleep, the provider receives a bounded selection
of private memory, interaction, goal, belief, affect, claim, prediction, and failed-action state.
Event payload values, API keys, filesystem file contents, action inputs, and capability tokens are
not included in the reflection context. Choose a provider whose data handling and retention terms
are acceptable for this private-state exposure; operator-facing privacy does not make the remote
provider blind to cognition inputs.

```bash
sudo systemctl status noyra
sudo journalctl -u noyra -f
curl --fail http://127.0.0.1:8765/health
```

The unit runs without root privileges and applies a read-only system filesystem, private temporary
directory, no-new-privileges, kernel protection, and an explicit write exception only for
`/var/lib/noyra`. `NOYRA_REQUEST_TIMEOUT_SECONDS` is one elapsed-time budget from
the request line through headers and body, also shared with an async handler bridge
and upgrade metadata reads. Receiving another byte does not reset it. Slow or
incomplete requests close the connection; bounded async work is cancelled and its
existing ownership/drain protection remains in effect. Choose a budget that permits
legitimate uploads, and keep an equivalent or shorter timeout at the reverse proxy.

Development-channel version checks resolve the configured branch to an immutable Git commit
SHA and read only that commit's date/title metadata; they do not download the per-file patch list.
The reference and commit responses retain separate small body limits within one shared deadline.
The stable-release signature and evidence-verification path is unchanged.

## Docker Compose

Docker cannot normally inspect encryption below the host volume. Compose therefore requires two
read-only bind mounts outside the data volume: the backup keyring and a short-lived, root-owned host
attestation. The attestation JSON uses this exact schema and scopes the claim to the container path:

```json
{"format":"noyra-volume-attestation/v1","data_root":"/var/lib/noyra","encrypted":true,"provider":"host-luks","volume_id":"operator-recorded-volume-id","expires_at":"2026-08-19T00:00:00+00:00"}
```

Create both host files under a root-controlled directory, make the attestation non-writable by the
container identity, and renew it before `expires_at`. Set `NOYRA_BACKUP_KEYRING_HOST_PATH` and
`NOYRA_VOLUME_ATTESTATION_HOST_PATH` in `.env`; the example `.runtime/at-rest` paths are development
placeholders only. Then fill the immutable identity and other secret values and run:

```bash
docker compose build
docker compose up -d
docker compose ps
curl --fail http://127.0.0.1:8765/health
```

Compose explicitly selects `NOYRA_PROFILE=production` with
`NOYRA_DEPLOYMENT_PROFILE=container_internal` and forces the container listener to
`0.0.0.0:8765` so the container network can reach it, but publishes the host port only on
`127.0.0.1`. The container-internal profile is the only production exception to the loopback
listener rule; it is valid only because the host binding remains loopback-only. The standalone
image defaults to loopback and rejects non-loopback plaintext; changing either binding is an
explicit deployment decision that must be paired with a TLS reverse proxy and authentication. Compose also uses a
read-only root filesystem, drops Linux capabilities, disables privilege escalation, limits process
creation, and stores the subject database in the `noyra-data` volume.

### Container production automation acceptance

Production automatic payment and policy-auto migration use the same signed acceptance
as native installations. Manual deployments need no additional mount. To enable production
automation after real environment acceptance:

1. Build from the exact reviewed clean source commit. Set `NOYRA_SOURCE_SHA` in `.env`
   to that full 40-character commit before building; it is baked into the image as a
   root-owned, read-only source marker. Setting a runtime environment value alone has no effect.
2. Independently provision the trusted base64 Ed25519 public key as `public-key` and the
   signed matching acceptance as `external-gates.json` in an absolute root-controlled host
   directory, for example `/etc/noyra/container-acceptance`. All ancestors must be root-owned
   and not writable by group/others. Use mode `0755` for directories and `0644` for these
   non-secret files so the unprivileged container can verify them. Never obtain the trust key
   from the same untrusted download as the evidence.
3. Set `NOYRA_RELEASE_ASSURANCE_HOST_PATH` to that directory in `.env`, then use:

```bash
docker compose -f docker-compose.yml -f docker-compose.assurance.yml build
docker compose -f docker-compose.yml -f docker-compose.assurance.yml up -d
```

The optional overlay mounts the existing directory read-only and refuses to create missing
host paths. Missing, mismatched, unsigned or tampered evidence keeps production automation
blocked. Pause, disable, manual approval and reconciliation remain available. After changing
source commits, provision matching reviewed evidence and rebuild; a previous release's evidence
does not authorize a different image. The source marker is a trusted build operator statement,
not proof that an arbitrary third-party image was built correctly. Verify source/image provenance
before deployment. Real image build and host ownership checks remain part of external acceptance.

## Backup and recovery

Noyra backups are offline, bounded, and encrypted with the separate versioned backup keyring. The
command acquires the same process lock as the service, uses SQLite's backup API for a consistent WAL
snapshot, packages the persistent data tree, and writes chunked AES-256-GCM with an authenticated
file manifest. It refuses to run while the service owns the subject:

```bash
sudo systemctl stop noyra
sudo install -d -o noyra -g noyra -m 0700 /secure-backups
sudo -u noyra env \
  NOYRA_DATA_DIR=/var/lib/noyra \
  NOYRA_AT_REST_MODE=required \
  NOYRA_VOLUME_ENCRYPTION_BACKEND=auto \
  NOYRA_BACKUP_KEYRING_PATH=/etc/noyra/backup-keyring.json \
  /opt/noyra/current/.venv/bin/python -m noyra backup \
  --output "/secure-backups/noyra-$(date -u +%Y%m%dT%H%M%SZ).noyra-backup"
sudo systemctl start noyra
```

Rotate through an explicit request, retaining its identity and original source
expectation for every retry. Generate a request ID once and record the read-only
status:

```sh
request_id=$(/opt/noyra/current/.venv/bin/python -c 'import uuid; print(uuid.uuid4().hex)')
printf 'Retain this rotation request ID: %s\n' "$request_id"
sudo /opt/noyra/current/.venv/bin/python -m noyra backup-key status \
  --path /etc/noyra/backup-keyring.json --request-id "$request_id"
```

Copy `generation` and `observed_keyring_hash` from that status into the two
placeholders below. The `prepare` call does not replace the active keyring;
`resume` publishes only its recorded target:

```sh
sudo /opt/noyra/current/.venv/bin/python -m noyra backup-key prepare \
  --path /etc/noyra/backup-keyring.json --request-id "$request_id" \
  --expected-generation GENERATION_FROM_STATUS --expected-source-hash HASH_FROM_STATUS
sudo /opt/noyra/current/.venv/bin/python -m noyra backup-key resume \
  --path /etc/noyra/backup-keyring.json --request-id "$request_id"
```

If a response is lost or synchronization reports exit 3, keep the same ID and
inspect/resume it. Do not generate a new ID or substitute the newly visible
keyring generation as though the failed attempt had no effect. Old keys remain
available for earlier backups. Rotation preserves root-owned service-group
`0640` permissions and does not require changing the runtime database. See the
[command and exit-code contract](../development/backup-key-commands.md).

If status reports `pending_count` greater than zero, do not delete journal files
manually. Record its `pending_fingerprint`, then run `backup-key recover-pending`
with `--expected-pending-fingerprint` set to that exact value. Re-run status and
continue with the original request ID and source expectation only after recovery
reports success.

Restore only while the service is stopped and only to an absent or empty child directory on an
encrypted volume. Do not use the mount point itself: plaintext staging is created beside the target,
so the target and its parent must be the same encrypted filesystem. The restore authenticates every
chunk, rejects links/path traversal, verifies every file
hash and SQLite `quick_check`, and publishes the target only after all validation passes:

```bash
sudo systemctl stop noyra
sudo -u noyra env \
  NOYRA_AT_REST_MODE=required \
  NOYRA_VOLUME_ENCRYPTION_BACKEND=auto \
  NOYRA_BACKUP_KEYRING_PATH=/etc/noyra/backup-keyring.json \
  /opt/noyra/current/.venv/bin/python -m noyra restore-backup \
  --input /secure-backups/noyra-YYYYMMDDTHHMMSSZ.noyra-backup \
  --target /mnt/noyra-restore/data
```

Review the restored identity on a separate host or swap directories while stopped. Never start two
processes against the same copied identity. Keep the backup keyring in a separate protected/offline
backup; it is deliberately excluded from subject backups.

See [restore publication and retry boundaries](../development/backup-restore-publication.md)
for directory-sync failures, interrupted movement, and retained staging. Keep the
original encrypted backup until the restored copy has been independently verified.

## Subject storage and training export

The Windows desktop build and Ubuntu service use the same runtime and storage contract. Set
`NOYRA_DATA_DIR` to a dedicated writable volume. Noyra creates `subject/`, `training_raw/`,
`workspace/`, `cache/`, and `exports/` beneath it; project artifacts are kept outside the subject
data boundary. The SQLite database remains at the historical top-level path for upgrade
compatibility.

Training provenance records event metadata without copying payloads. The authenticated dashboard
provides `/api/config/training-policy` and the asynchronous `/api/admin/export-jobs` API with
`kind: training`; poll the returned job and download the artifact only after it is completed. The
legacy `/api/admin/training-export` GET route remains a compatibility shim that returns the same
`202` job response. Export packages contain eligible `events.jsonl` plus manifest and schema
metadata. Private psychology, credentials, model I/O, conversations, and workspace files are
excluded unless explicitly enabled. Keep downloaded training packages encrypted.

Training-policy updates must include the `expected_version` returned by the latest policy read. A
stale update returns `409` and the current policy. Long-running exports revalidate that exact consent
version and all policy fields at the atomic publication boundary; a committed revocation destroys the
pending archive and prevents the job from becoming downloadable.

Export cancellation is cooperative. Runtime and training workers check cancellation while copying
the database, streaming rows/workspace files, writing ZIP chunks, hashing, and before publication.
Graceful shutdown joins all export workers before releasing the subject process lock; restart cleanup
runs only after the next process owns that lock and preserves completed artifacts. Training export
work, deduplication databases, and pending archives stay below the managed
`$NOYRA_DATA_DIR/exports` tree; same-volume SQLite snapshot images stay at the data root and remain
included in quota accounting. The exporter enforces row, episode, shard, work-byte, archive-byte,
subject-quota, and minimum-free-space limits while writing. Normal exits remove all owned partials;
ownership-gated restart removes work/pending orphans, while P2-16's lock-aware stale scavenger
removes abandoned snapshots after its grace period. The v3 manifest records per-shard row counts,
byte counts, and hashes. These P1-07 contracts are verified on Windows; this host has no Ubuntu/WSL
or systemd runtime, so the Ubuntu and systemd execution remains a CI/release gate.

The bounded integrity audit now treats event cold segments as archived evidence rather than hashing
their `{}` hot-table tombstones. It reconciles manifest counts/timestamps and restored payload hashes
under one SQLite snapshot. A missing or ambiguous archive key, temporarily unavailable local object,
or exhausted synchronous verification budget is reported as degraded; proven manifest, ciphertext,
tombstone, or payload corruption is reported as P0 without overwriting a successful SQLite check.
This P1-03 verifier is available to the audit harness, but P1-02 production startup/periodic scheduling
and automatic safe pause remain release blockers. Key rotation and recovery still require the open
P1-11 keyring work.

## Updates and rollback

The installer uses versioned releases under `/opt/noyra/releases`. Each invocation creates a fresh
profile-specific virtualenv, validates imports before publication, and atomically replaces the
`/opt/noyra/current` symlink. When a current release exists, `/opt/noyra/previous` is recorded before
the switch. An install lock prevents concurrent upgrades. An already-active service is stopped and
restarted only after the new release passes both `systemctl is-active` and `/health/ready`; an
inactive or first-time service is left stopped. Code rollback is not a data rollback: database
migrations are forward-only, so a failed code deployment may still require restoring the recorded
pre-update backup before the old release can safely run.

### Upgrade from the management page

For releases containing schema117, also follow the
[workflow publication upgrade notes](workflow-publication-upgrade.md) for matched
backup material, unfinished requests and database rollback boundaries.

For the reviewed runtime/schema and recovery-format boundaries, also consult the
[runtime, database, and recovery compatibility table](runtime-data-compatibility.md).

After a native Ubuntu installation that includes the upgrade runner, open the HTTPS management page
and use **总览 → Noyra 版本与升级**. Select **检查最新版本** to read the official GitHub stable release
commit, then review its short SHA, commit time, and title before selecting **升级到最新版** and
confirming. The check is read-only. A confirmed task runs in a separate root-owned systemd service,
so closing the tab, losing the SSH session, or restarting the browser does not cancel it. Reopen the
management page to see its status and bounded progress summary.

The Ubuntu installer provisions the fixed systemd path trigger and recovery unit, keeps the runner
source checkout root-owned, and gives the Noyra service access only to submit a fixed SHA request and
read the redacted status. The stable runner verifies the latest non-draft,
non-prerelease tag, the latest successful quality workflow for its exact SHA,
and independently signed eight-gate evidence with the installed verifier before
running fetched installation code. It preserves the installed `base` or `cloud` profile.
It delegates backups, atomic release
switching, readiness checks, and code rollback to the existing installer. If the checked commit
changes before the runner fetches it, the request is rejected and the page asks you to check again.
If the service was stopped, the installer preserves that state. The upgrade task can finish with
`phase: installed_not_verified`. The management page displays this whenever it lacks readiness
confirmation for the installed release, including when the installer cannot persist its readiness marker.
`phase: readiness_verified` confirms that the installer recorded a successful readiness check.

### Encrypted restart and recovery after migration

After unlocking the verified mount, the stock helper starts the application and
restores the enabled upgrade watcher if absent. It first runs the enabled
interruption recovery unit unless an upgrade is active. Disabled watchers remain
disabled. The installer refreshes the known unmodified legacy helper only; review
locally customized copies separately. Re-running unlock on the mounted volume
also retries watcher startup. Do not submit another request during recovery.

The default readiness budget is 360 seconds after service start, including
time for a delayed SQLite recheck. Only HTTP 200 from loopback counts. For
custom scan budgets set an appropriate explicit --ready-timeout (maximum 1800).
Read-only Git status probes disable optional writes so a root refresh under
umask 0027 does not replace the service-readable index. Existing unreadable
indexes require an operator to verify the official root-owned checkout and
restore read access to the index before the first upgrade. Never grant write access.

If readiness fails after migration, inspect the root installation report,
selected release, actual schema, verified backup and live health separately.
An incompatible prior release must not be selected for automatic restart.
A retained target is not proof of success. Keep the service stopped until
the selected release, components and schema are confirmed compatible. Verify
the cold backup before a controlled start or a matching code-and-data restore.
A later recovery never rewrites the original failed job as successful.

Stable is the default. Provision the release reviewer's **public** Ed25519 key
(base64 raw 32 bytes, independently obtained) as root-owned mode 0644 at
`/etc/noyra/release-evidence-public-key`; never download the trust key together
with the artifact being verified. Missing key/evidence/quality rejects the
upgrade and leaves the current service running. Evidence is copied into the
release directory, so rollback also selects the matching evidence.

For a staging host, root may explicitly write `development-main` plus a newline
to `/etc/noyra/upgrade-channel` (root-owned mode 0644). The management page labels
this channel as unverified for production. Set the file to `stable` or remove it
to restore the default. The application cannot choose a channel, URL, ref, or
command through the upgrade request. Development upgrades do not grant
production automatic payment or policy-auto migration authorization.

This workflow currently applies to the native Ubuntu/systemd installation. Docker and other deployment
types continue to use their deployment-specific update process. An older Ubuntu installation must be
updated once through the existing installer before this management-page control becomes available.

Run the deployment audit before an update. The installer also creates an encrypted cold backup
outside `/var/lib/noyra` before replacing an existing release:

```bash
bash ./scripts/audit-deployment.sh --static
sudo ./scripts/install-ubuntu.sh --profile base --release-id "$(git rev-parse --short=12 HEAD)-$(date -u +%Y%m%d%H%M%S)"
```

The installer is intentionally run as root for release and systemd changes, but it runs the cold
backup itself through `runuser` as `noyra`. The backup keyring therefore remains `root:noyra` mode
`0640`; do not change it to a root-only `0600` file or make it globally readable. A per-upgrade
staging directory is temporarily `root:noyra` mode `1770` so the service account can create the
encrypted file and fsync its parent directory; root-owned marker and lock files remain mode `0600`.

Static deployment contracts do not need pytest or a repository venv. For the
full developer audit, prepare a separate environment once, as the checkout
owner (do not install tools into the running release):

```bash
bash /srv/noyra/scripts/prepare-audit-environment.sh
bash /srv/noyra/scripts/audit-deployment.sh --full
bash /srv/noyra/scripts/audit-release.sh
```

The scripts work from any current directory, prefer `.audit-venv`, and accept an
explicit `NOYRA_PYTHON` executable path. `NOYRA_AUDIT_BOOTSTRAP_PYTHON` selects
the Python used to create the audit venv. Missing tools print the exact setup
command. Full audit requires developer dependencies and is separate from
service readiness or real-host acceptance.
Root validates the artifact, publishes it as `root:root` mode `0600`, and restores
`/var/backups/noyra` to root-only mode `0700` before continuing.
The staging directory carries root-owned marker and lock files and is accepted only with the
expected UID/GID, mode, link count, and filesystem device. The lock is held across the `runuser`
backup process so a hard-killed parent cannot be mistaken for an orphan while its child is still
running. If cleanup cannot restore the root-only boundary, the
installer leaves Noyra stopped. If `runuser` is unavailable, the installer refuses to stop the
service or begin the upgrade.

The default `/var/backups/noyra` directory may be created by the installer under the root-owned
`/var/backups` parent. A custom `--backup-dir` or `NOYRA_UPGRADE_BACKUP_DIR` must already exist;
every path component must be a real root-controlled directory with no group/other write
permission, and the final directory must be `root:root` mode `0700`.
Provision it before upgrading, for example:

```bash
sudo install -d -o root -g root -m 0700 /secure-backups/noyra
```

Use `--profile cloud` when S3 archive support is required. `base` and `cloud` are never installed
into the same virtualenv. A dependency, backup, pointer, or readiness failure leaves the old
release selected; if the service was active, the failure handler restores the old code and starts
it again. The data backup is intentionally retained for operator review. Code rollback is not a
data rollback: database migrations are forward-only, so if the new process has already migrated
the database, stop the service and restore the pre-update backup to an empty child directory on an
encrypted volume, then re-point/start the known-good release only after checking identity and
integrity.

If a failed installation cannot safely remove its newly published, unused code
release, it leaves Noyra stopped and reports a cleanup failure. The installer
checks for mounts at or below that release before deletion, including same-device
bind mounts, and uses `rm --one-file-system` for the deletion itself. An unavailable
mount listing or a deletion error also blocks automatic restart. Keep release
directories free of mounts while installation and failure recovery run; this check
does not serialize concurrent mount changes by an administrator. Review retained
paths while stopped, preserve the data backup, and resolve the mount or permission
problem before retrying. A schema-incompatible old release still requires the
existing data-recovery procedure; cleanup does not override that safeguard.

To select the recorded previous code release after a failed deployment:

```bash
sudo ./scripts/install-ubuntu.sh --rollback
sudo systemctl status noyra
curl --fail http://127.0.0.1:8765/health/ready
```

If the management session is unavailable, inspect the fixed upgrade service and its redacted journal
summary as a recovery path:

```bash
sudo systemctl status noyra-upgrade.service noyra-upgrade.path
sudo journalctl -u noyra-upgrade.service -n 80 --no-pager
sudo cat /var/lib/noyra/upgrade/status.json
```

Do not run the installer manually while the management task is active; both routes use the installer's
exclusive lock, and the second attempt will be refused.

Do not delete `/opt/noyra/releases/<id>` while it is selected by `current` or `previous`. Keep at
least one verified backup keyring copy separate from the subject data; losing retired key material
makes the corresponding encrypted backup intentionally unavailable.

`SIGTERM` and `SIGINT` stop the service loop, close the HTTP listener, cooperatively cancel and join
export workers, and only then release the subject lock. Systemd waits up to 30 seconds before
escalating; forced process termination ends every worker before the operating-system lock can be
acquired by a replacement process.

## Operational boundaries

For a remote staging deployment, use the reproducible runbook and read-only evidence collector in
[`remote-validation.md`](remote-validation.md). It keeps port 8765 on loopback, uses an SSH tunnel,
and separates service soak, deterministic synthetic soak, fault injection, and restore evidence.

- `/health` proves the process can read public lifecycle state; it is not proof that a remote model
  provider or every external source is reachable.
- The default six-hour deep-sleep interval can be changed with `NOYRA_DEEP_SLEEP_SECONDS`.
- Economy and deep cognition providers are configured independently with
  `NOYRA_ECONOMY_MODEL_GROUPS_JSON` and `NOYRA_DEEP_MODEL_GROUPS_JSON` or through the
  authenticated configuration panel. Provider API keys are stored under the runtime data
  directory's `secrets/models` path and must remain writable only by the service account.
- HTTP messages are communication invitations. Successful POST delivery never creates a goal or an
  action. The web endpoint fixes its channel and counterparty identity; callers cannot select a
  public or external transport channel.
- `GET /api/mailbox` requires the read token; `POST /api/interactions` requires the operator token. The mailbox returns
  web-channel transmission records only, never private rationale, appraisal, affect, model prompts,
  or idempotency keys. Keep it behind the same authenticated local access path as the dashboard.
- `NOYRA_INTERACTION_COOLDOWN_SECONDS` limits how frequently invitations receive a decision, and
  `NOYRA_MAX_INTERACTION_MODEL_CALLS_PER_DAY` sets a separate global daily cap for interaction
  deliberation. Reaching this cap does not stop world cognition.
- `NOYRA_MAX_SLEEP_MODEL_CALLS_PER_RUN` bounds reflection attempts for one sleep and
  `NOYRA_MAX_SLEEP_CONTEXT_CHARS` caps its serialized private context. Invalid proposals are rejected
  locally; provider failure or budget denial eventually commits a conservative no-change reflection
  so the lifecycle can still enter deep sleep.
- `NOYRA_GOAL_GOVERNANCE_INTERVAL_SECONDS` spaces awake goal reviews,
  `NOYRA_MAX_GOAL_GOVERNANCE_MODEL_CALLS_PER_DAY` caps their daily remote calls, and
  `NOYRA_MAX_ACTIVE_GOALS` limits simultaneous active directions. Goal governance receives no raw
  human message text and cannot invoke a tool or external channel.
- `NOYRA_ACTION_DELIBERATION_INTERVAL_SECONDS` spaces autonomous investigations,
  `NOYRA_MAX_ACTION_DELIBERATION_MODEL_CALLS_PER_DAY` caps their remote deliberation calls, and
  `NOYRA_MAX_WEB_ACTIONS_PER_GOAL_PER_DAY` prevents one goal from monopolizing authorized reads.
  M14 permits only read-only fetches of capability-authorized HTTPS sources. By default the
  environment-managed capability covers public HTTPS; set
  `NOYRA_WEB_READ_PUBLIC_BY_DEFAULT=false` to limit it to configured source hosts.
- `NOYRA_RESEARCH_INTERVAL_SECONDS` spaces autonomous source discovery,
  `NOYRA_MAX_RESEARCH_MODEL_CALLS_PER_DAY` limits research planning, assessment and fallback calls,
  and the round/result/source settings bound each run. Search API resources have their own hourly
  limits configured in the dashboard. Browser search has a separate hourly limit and uses a public
  Bing RSS search surface without an API key or extra model call. With no configured API, Noyra
  chooses model or browser fallback; discovered URLs remain candidates until normal source
  activation and observation.
- Web content remains untrusted data. Cognition and action proposals are locally validated before
  claims, predictions, affect, goals, observations, or action records are committed.
- Outcome evaluation runs before new goal governance. It consumes no model token and uses only
  durable action, observation and research records. Candidate search sources never count as goal
  progress; one verified new observation advances a goal by no more than
  `NOYRA_MAX_GOAL_PROGRESS_DELTA_PER_OUTCOME`.
- Epistemic review uses only analyzed observations to revise beliefs or settle due predictions.
  Confidence changes are bounded by `NOYRA_MAX_BELIEF_CONFIDENCE_DELTA`; insufficient evidence
  leaves a prediction open. Its daily model calls have a separate limit.
- `GET /api/runtime-logs` requires the read token; exports require the export token. The export
  contains private psychology, communications, observations, model outputs, actions, sleep and
  recovery records. Secret files and environment variables are excluded and credential-shaped
  fields are redacted, but the resulting archive must still be stored encrypted. Disable the
  endpoint with `NOYRA_DEVELOPER_LOG_EXPORT_ENABLED=false` after development introspection is no
  longer required.
- Daily budget boundaries use UTC. The dashboard and exported manifests label timestamps with
  their UTC offset; do not assume a local-midnight reset when reconciling provider invoices.
- Telegram, Feishu, QQ and WeChat are configured as operator-owned HTTPS adapters; email uses an
  SMTP endpoint. A message is only an intent until its delivery record reaches `delivered`.
  For QQ AppSecret custody and rotation, follow the [inbound authentication guidance](../development/inbound-authentication-retries.md#qq-appsecret-custody-and-rotation).
- Long-term memory recall is local and consumes no model token. Recall access history and
  consolidation decisions are included in the developer export. Consolidation archives weak
  inactive memories instead of deleting them; tune its interval, age thresholds and minimum active
  set with the `NOYRA_MEMORY_*` settings.
  With both planning switches enabled, each dedicated mount admits up to two live
  protected plans (800 MiB shared admission budget, 400 MiB per plan including
  rollback journal allowance, plus 64 MiB free reserve). This is not an OS quota.
  A busy pool, unsafe layout, or insufficient space selects a 64 MiB SQLite RAM
  page limit per fallback plan, not a process RSS limit. No system temp spill.
  Admission scans at most 256 subject folders plus one overflow check. If full,
  new subjects use RAM. Only validated, exclusively locked stale plan files are removed.
  The operator runtime summary `memory_maintenance` reports process-local status,
  last selected mode, consecutive cache deferrals and earliest retry (300 seconds
  after a cache failure; the scheduler may run later). Restart clears these metrics.
  Timings in ms describe the latest due tick, not an entire multi-tick round:
  `planning_ms` includes eligibility checks, `prepare_ms` covers optimistic revalidation,
  `compare_ms` is optional snapshot comparison, and `apply_commit_ms` includes
  `receipts_ms` but excludes acquiring the writer and any prior comparison. This is
  not an exact lock duration. `writer_window_ms` measures from successful writer
  admission through commit (including any snapshot comparison and context cleanup),
  not SQLite's exact lock lifetime. Missing phases are not measured zeros.
  Cooperative scheduling is opt-in and applies to optimistic large plans only.
  After a full no-change round, the same process may recheck an unchanged snapshot
  without starting a new round. This is **not** receipt deduplication: no synthetic
  success, event, acknowledgement or durable evidence is produced by a scheduling
  check. Every actual round still requires complete logical member evidence.
  The operator summary distinguishes `verified_idle` from `completed`. Only rows
  proven retained independently of age qualify. Pending work, a lost baseline,
  restart, freeze or generation change prevents reuse. At most six consecutive
  checks are allowed, with a full round due by the seventh interval or seven days
  (whichever comes first, without shortening longer configured intervals).
  On writer promotion contention, `yielded` allows business writes a 30-second
  head start once per predecessor before normal serialized fallback. This does
  not bound the duration of the subsequent write transaction. Switch off for
  strict per-interval evidence; restart to apply. No schema change is needed.
  Schema 128 adds optional one-hop receipt storage. With delta writes enabled,
  a fully retained large round can refer to the exact ordered prefix from an
  earlier fully retained round in the same process. Up to 4096 additional rows
  are written in full (including previous additions); after six uses the next
  round establishes a fresh baseline. Missing baselines or changes beyond the budget fall back to full receipts. No prior rows are deleted.
  Since schema 129 the physical tail may also contain strengthening, duplicate
  archival or summary actions. Committed rounds additionally bind the ordered
  tail member hashes with `mixed-tail-v1`. Retained-only seals remain unchanged.
  On WAL contention the delta writer tries one full comparison on a second read
  snapshot before acquiring the writer (`read_compare_ms`). A second race still
  requires serialized comparison; this does not guarantee a maximum lock time.
  Schema 130 also supports sparse differences, under the same opt-in flag.
  For a run with `memory_receipt_exclusions`, start from the referenced full
  retained baseline and omit exactly those source IDs. Add the run's physical
  members in action order. An excluded ID with a new receipt is replaced;
  without one it is absent from this round, not deleted from history. Each set
  is capped at 4096 entries, at least one member must be inherited and the
  six-use limit still applies. The `sparse-v1` seal binds the subject, run,
  baseline, inherited count, timestamp, full baseline membership digest,
  sorted exclusions and ordered physical member hashes. Do not interpret
  physical rows alone as a complete round. Old readers require rollback.
  Schema 131 records a database-wide revision for inserts, updates and deletes
  on memories, revisions and accesses. These triggers run even when the fast
  path is disabled. The revision is local, not exported, and never reused across
  transactions or restarts. After full fingerprint validation on a pinned WAL
  reader, a failed promotion may compare the trigger definitions, schema cookie,
  revision and complete planning boundary under the writer lock (`fence_ms`).
  Only an exact match skips a second scan. Other subjects' memory writes also
  invalidate this shortcut. Missing guards or uncertain state retain the existing
  comparison/retry behavior. Privacy and predecessor checks remain mandatory.
  Requires exclusive application ownership of the database and ordinary SQLite
  DML with triggers enabled; do not use with external writers or live file swaps.
  Budgeted maintenance requires incremental planning. Linux headroom is the
  minimum of host MemAvailable and readable cgroup v2 limits less current usage
  plus inactive file cache. This is an estimate, not an OS reservation. Missing
  telemetry alone never pauses work. Below 256 MiB the planning batch is capped
  at 256 rows and SQLite cache targets drop to 4 MiB (plan) and 8 MiB (large
  writer). Below 96 MiB the worker waits 60 seconds up to three times before
  allowing a reduced-budget attempt. Continued pressure does not restart that
  delay on every batch. This does not guarantee a process RSS limit.
  With cooperative and fenced operation enabled, eligible read-only idle checks
  release the reader between dispatches. Each slice targets 250 ms / 8192 rows
  (75 ms / 2048 rows under pressure), checked after each 64-row page. This is
  not a hard deadline. The cursor only tracks scheduling progress: a stale
  fence or changed input requires fresh validation. Actual writes always use
  the normal full validation and atomic commit path. `validated_rows` and
  `slice_ms` describe progress and timing, not a successful consolidation.
  The runtime export contains physical rows plus `memory_receipt_deltas`
  and `memory_receipt_exclusions`. For runs without exclusions:
  For a delta, concatenate the referenced full run and its own suffix, each
  ordered by member ID. Inherited members preserve their source receipt hash and
  timestamp; the new seal binds subject, both runs, prefix count, child time and
  SHA-256 of the ordered length-prefixed UTF-8 source IDs (retained-v1).
  `reviewed_count` counts logical members, not only newly inserted rows. Only
  enable with compatible consumers. Privacy review limits still apply to the
  expanded history. Turning off writes leaves validation and expansion enabled.
  Prepared receipt IDs use a random round prefix and a traversal ordinal. Treat
  member IDs as opaque identifiers, not authorization tokens or timestamps.
- Proactive social cognition considers one known human relationship at a time, only after a channel
  has already been established by an interaction. It may record a contact or help-request delivery
  intent in the durable mailbox, or choose to wait. The built-in web mailbox is a local transport
  record, not proof that an external service delivered the message. No-contact, cooldown and severe
  conflict boundaries are enforced before any social model call. Tune its interval, daily calls and
  private context size with the `NOYRA_SOCIAL_*` settings.
- The operational self-model is formed only after one completed sleep and is stored as an immutable
  revision history. It can cite only supplied events, memories, beliefs, goals, relationships and
  sleep-derived personality candidates. The remote provider receives this bounded private context;
  the public state exposes only version, status and update time. Tune review cadence, daily calls and
  context size with the `NOYRA_SELF_MODEL_*` settings.
- Intrinsic attention converts durable goal tension, unresolved sleep questions, strong affect,
  relationship tension and self-model uncertainty into a private agenda. Each tick processes at
  most one agenda item, cannot execute tools or communicate, and uses independent interval and daily
  call limits. Repeated no-change thoughts enter cooldown, identical conclusions are rejected, and
  internally generated goals require current affect plus a separate daily limit. Tune this behavior
  with the `NOYRA_THOUGHT_*` settings.


## Installation outcomes and explicit startup (2026-10-22)

The installer builds public program artifacts with a scoped `umask 0022`, regardless
of the caller's mask. Data, backup and key permissions are unchanged. Deployment
maintenance runs with the staged/new release's isolated Python (`-I`); it does not
require a globally installed `noyra` or an old release's dependencies. A dependency-free
release-space check precedes dependency installation; the full storage/backup budget
runs before stopping the existing service. The full preflight conservatively retains
its additional 2 GB release reserve even after building; low-space machines may
therefore need more free space than before.
A real `noyra`-user import check runs before stopping the old service and again
after publication, before migration. The release includes its own
`deployment-maintenance.py` entrypoint.

An already stopped service stays stopped by default. Installation/schema completion
is **not** runtime-readiness verification. After reviewing configuration and resource
budgets, explicitly opt into startup and readiness checking with:

```bash
sudo ./scripts/install-ubuntu.sh --profile base --start
```

This starts the service for this installation; it does not imply boot auto-unlock or
change the service's enablement policy. `--start` cannot be combined with `--rollback`.
A running service continues to be restarted and checked after an upgrade as before.
No automatic payment, external-gate result, or disk auto-unlock is enabled by this flag.

Once the managed installation lifecycle begins, normal success and failure exits
write a root-only JSON outcome to `/opt/noyra/install-reports/install-*.json`
(directory 0700, files 0600). The report records the last phase, exit status, selected
release, backup verification, migration attempt/completion, service/startup intent,
and whether readiness actually passed. It does not dump environment variables, raw
command output or credentials. Failure to persist it is reported explicitly without silently
rolling back a successfully deployed database. Argument-validation failures before
this lifecycle, initial prerequisite/storage checks, and SIGKILL/power loss cannot
produce a final report; absence is not success.

Code-only rollback checks the previous version's schema compatibility before stopping
or switching, and rechecks after stopping. Failure after migration but before pointer
publication must also pass the old-schema contract before restarting old code; otherwise
the new runtime is retained and the service stays stopped for recovery. The installer
never automatically overwrites migrated data from a cold backup. Read the saved recovery
manifest and restore a verified compatible backup when required.
