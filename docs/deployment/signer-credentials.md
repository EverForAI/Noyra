# Signer credentials on systemd

The self-hosted signer unit reads `wallet-password`, `sepolia-rpc-url`, `signer-token` and `transfer-policy`
directly from systemd's read-only credential directory. Its command line contains `%d/<name>`
paths, never credential values. The unit does not copy credentials into `/var/lib/noyra-signer`.
The wallet keystore and signer request database remain in that private state directory.

## Provisioning

The checked-in unit uses these input files:

| Credential | Root-managed input file |
| --- | --- |
| Wallet password | `/etc/noyra-signer/credentials/wallet-password` |
| Sepolia RPC URL | `/etc/noyra-signer/credentials/sepolia-rpc-url` |
| Signer bearer token | `/etc/noyra/credentials/staging-signer-token` |
| Signer transfer policy | `/etc/noyra-signer/credentials/transfer-policy` |

Keep input directories root-owned and private (`0700`) and files root-owned with mode `0600`.
Systemd reads these inputs as the service manager and presents separate read-only credentials
accessible to the service account. Systemd may use service ownership or a root-owned file
with a named-user read ACL. The input files remain intentionally persistent: removing the
extra state-directory copies does not encrypt, delete or rotate the original inputs. Protect
those inputs and any backups independently. Do not print their contents in validation output.

The mounted credential directory can be a separate filesystem. The signer password reader
accepts that layout while checking the credential is a stable regular file with one hard link,
no symlink/reparse path components and private POSIX ownership/mode. Password spaces are
preserved. A root-owned systemd ACL file is accepted only inside `CREDENTIALS_DIRECTORY`,
on its own read-only mount, with an exact ACL granting read access to that service UID and
no other non-root user or group. This does not relax ordinary credential-file permissions.
Only one terminal LF or CRLF is removed from a password. RPC URL and bearer-token credentials use
the existing bounded single-line reader. Invalid credentials fail before keystore decryption
or signer state is opened. The ordinary wallet-file reader retains its private-directory and
filesystem checks; Windows password reads retain the existing wallet ACL checks.

## Independent Sepolia transfer policy

Provision the root-managed `transfer-policy` credential before starting the upgraded signer.
Save a UTF-8 JSON object of up to 32 KiB with keys sorted and no spaces outside strings.
The disabled example uses a placeholder source address and illustrative limits. Set the source
to the keystore's address and review every cap for the test deployment before enabling transfers.

```json
{"allowed_recipient_addresses":[],"chain_id":11155111,"enabled":false,"max_daily_exposure":"100000000000000","max_daily_order_count":1,"max_fee_per_gas":"2000000000","max_gas_limit":30000,"max_monthly_exposure":"500000000000000","max_monthly_order_count":5,"max_single_amount":"1000","policy_version":1,"schema_version":1,"signer_id":"staging-signer-01","source_address":"0x1111111111111111111111111111111111111111"}
```

- To allow new transfers, set `enabled` to `true` and list the permitted recipient addresses.
  Use lowercase canonical addresses. Amount and fee fields are positive decimal strings in wei.
  Gas and count ceilings are positive JSON integers. Increment `policy_version` on every edit.
- The single-payment cap applies to principal. Daily and monthly amounts include principal plus
  the maximum gas charge. Each authorized payment counts once, using UTC at reservation.
  Pending and unknown requests also consume capacity in later periods. Looking up a receipt
  leaves those reserves in place. Keep the signer paused if the outstanding history needs review.
- Set `NOYRA_WALLET_SIGNER_TRANSFER_PROTOCOL=2` on the Noyra client connected to this signer.
  Preserve both transfer routes in the proxy. New requests use `/v2/transfer`. The v1 route
  serves existing matching request IDs only. The protocol setting selects one route for sending.
  Leave it at the default for providers using the existing v1 protocol.
- For schema 1 the signer verifies transaction fields and its own budget. The main
  application still owns business-order approval.

Before an upgrade, pause the application's payments and stop the signer. Verify a consistent
backup of its private SQLite state and encrypted keystore, including committed changes still in
the WAL. Validate the updated code, unit, policy
and client on an isolated copy. The migration retains recoverable historical transfers and their UTC
usage. Unresolved older history and inconsistent budget records block new transfers while the
signer continues to serve existing reconciliation routes. Keep
such deployments paused pending reviewed reconciliation. Keep the state database on code rollback.
The upgraded database rejects writes from an older signer that omit the authorization linkage.

## Independently approved business orders

Set `schema_version` to `2` to require independent order approval. The host administrator pins
the public key and a unique 128-bit deployment audience. An issuer in a separate trust domain
reviews the policy and orders and signs the complete revision with its Ed25519 private key.
Provision only the resulting policy credential to the signer. The existing v2 transfer request
uses the application's payment order ID as `payment_id`.

A schema-2 policy extends the fields above with `order_approval_audience` (32 lowercase hex
characters), `order_approval_key` (64 lowercase hex characters), `approved_orders` (at most
32 entries), and `order_approval_signature` (128 lowercase hex characters). Each entry has these
fields.

| Field | Meaning |
| --- | --- |
| `payment_id` | The exact application order ID. Each ID may appear once per revision. |
| `recipient` | Exact lowercase recipient address. |
| `amount` | Exact principal in wei as a positive decimal string. |
| `max_gas_limit` | Maximum gas for the order as a JSON integer. |
| `max_fee_per_gas` | Maximum fee per gas in wei as a positive decimal string. |
| `not_before`, `expires_at` | UTC Unix seconds as JSON integers. Start is inclusive and expiry is exclusive. |

The issuer signs the UTF-8 canonical JSON of `{"domain":"noyra/signer-order-approvals/v1","policy":<complete policy with the signature field omitted>}`.
Sort object keys, use compact separators, preserve array order, and exclude the final newline
from the signing bytes. `approval_signing_message` in the signer approval module implements this
encoding. Signer startup and preflight verify the supplied signature. Keep the old policy and
approval revisions for audits. The signer ledger records the policy digest and the consumed
order approval digest for each new authorization.

Keep order execution paused while preparing and switching a policy revision. Increase
`policy_version` and sign and install the complete replacement policy. Omit orders to revoke
them before reservation, or provide an empty approval list to prevent all new reservations.
A stopped signer is required for a clean cutover. Existing reservations and finalized or unknown
results retain their original accounting and reconciliation behavior. Once the database binds a
schema-2 policy, it requires that schema and the same deployment audience for new transfers.
Schema 1 remains available for databases that have never enabled independent approvals.

## Preflight and reconciliation

Pause application payments and stop the signer for state maintenance. Keep a verified backup of
its database and encrypted keystore. Use SQLite `VACUUM INTO` to create a consistent copy at a new
path in a private directory. Run preflight with the policy file intended for deployment.

```sh
python -m noyra signer-state preflight --snapshot /private/signer-copy.sqlite3 \
  --policy-credential /private/transfer-policy
```

Preflight accepts a standalone SQLite snapshot in rollback journal format up to 64 MiB. It checks
integrity and simulates migration and policy binding in memory. The JSON report describes policy
and history eligibility. RPC availability and remaining budget are outside the check. Exit status 1
indicates that history blocks new transfers. Exit status 2 indicates a failed operation.

After the signer has migrated the original database and bound its current policy, stop it before
reconciliation. On POSIX run as the account that owns the signer database. A transient systemd unit
can load the same root-owned policy and RPC credentials for that account while the signer is stopped.
Pass the original request ID, recorded transaction hash and a reference to the operator's review.

```sh
python -m noyra signer-state reconcile --state /private/signer.sqlite3 \
  --request-id 'ORDER_ID:attempt:1' --tx-hash 'RECORDED_TRANSACTION_HASH' \
  --review-reference 'OPS-42' --policy-credential /private/transfer-policy \
  --rpc-url-credential /private/sepolia-rpc-url
```

The configured RPC provider must support the `finalized` block tag. The command checks chain,
canonical inclusion and the stored transfer fields, then commits the status and review record
in one transaction. A reverted transaction still counts as a recorded broadcast and retains
its maximum exposure charge. Current-format requests retain their original reservation period.
Legacy requests without a recorded reservation count in the UTC period of review. An identical
repeat returns the original review result, including whether history was blocking transfers then.

Missing transfer envelopes, missing finality evidence and inconsistent authorizations preserve
the existing reservation or hold. Run preflight on a fresh copy to see whether history still
blocks new payments.

## Updating a deployment with the older unit

Install the updated Python code and unit together. The old password reader rejects a separate
systemd credential mount, so deploying only the unit is insufficient. During a planned signer
maintenance window:

1. Stop `noyra-signer.service` and confirm it is inactive.
2. Install the matching code and unit. Preserve the encrypted `wallet.json`, `signer.sqlite3`
   and any SQLite companions; these contain wallet identity and broadcast reconciliation state.
3. Check for the three legacy plaintext copies below. If present, remove only those copies
   while the signer is stopped:

   ```sh
   sudo rm -f -- /var/lib/noyra-signer/.wallet-password \
     /var/lib/noyra-signer/.sepolia-rpc-url \
     /var/lib/noyra-signer/.signer-token
   ```

4. Run `systemctl daemon-reload`, start the signer, and verify loopback health/authentication
   using the deployment's normal private checks. Confirm no legacy credential copies reappear.

The code update does not automatically delete existing files, restart a running signer, or
rotate any credentials. File removal is not a claim of secure physical erasure. Review old
backups separately if they may contain legacy plaintext copies.

## Failure and validation boundaries

Systemd invokes `ExecStopPost` after an unexpected process exit, including a killed main
process; a process SIGKILL by itself is not evidence that this hook is skipped. Host power loss
can prevent userspace cleanup. Direct credential reads remove the need for an application
cleanup command for extra plaintext state files. Systemd manages the credential mount lifecycle.
This does not remove decrypted key material from a live signer's memory or replace host security.

The opt-in integration test starts an isolated transient test unit with a non-root account and
synthetic credentials/keystore on `/run` tmpfs. It executes the actual signer CLI and keystore
decryption with RPC and the listening server replaced by local test doubles. It checks private,
read-only credential mounts, SIGKILL followed by automatic restart, absence of plaintext in the
state directory, and credential mount removal after stop. It never contacts a chain, broadcasts
a transaction, or operates `noyra-signer.service`.

On a dedicated root-run Ubuntu systemd test host, with the project and interpreter readable by
the test account:

```sh
NOYRA_TEST_SYSTEMD_CREDENTIALS=1 PYTHONDONTWRITEBYTECODE=1 \
  python -m pytest tests/test_signer_systemd_credentials.py \
  tests/test_signer_approval_lifecycle.py -q
```

The lifecycle test signs two policy revisions from a separate system account. The signer runs
under its own account in an isolated network namespace with a loopback HTTP server and a synthetic
Sepolia RPC. The test checks an approved order, a denied unapproved order, policy revocation across
restart, and restoration of a lost broadcast result from a simulated finalized receipt. Run the same
operational sequence on a dedicated Sepolia deployment with an independently managed issuance key
and an RPC provider that supports finalized receipts before enabling payments there.

Systemd references: `systemd.exec(5)` (Credentials, `%d`) and `systemd.service(5)`
(`ExecStopPost`). Ubuntu 24.04/systemd 255 is the integration target. The test covers process
failure and restart, not physical power-loss or secure-storage erasure guarantees.
