# Proposal: storing CloudFS credentials outside plain-text files

Status: requirements and options, for discussion
([#113](https://github.com/trouchet/cloudfs/issues/113)). Nothing here is
implemented. The current behaviour and how to limit it are in
[CREDENTIALS.md](CREDENTIALS.md#persistent-secrets-on-disk).

## The problem

`CREATE PERSISTENT SECRET` uses DuckDB's `local_file` storage. The file is
`0600`, but its contents are plain text. For CloudFS, it holds long-lived
credentials: VFS tokens, SSH passwords, Google service account keys, client
secrets, and the OAuth refresh tokens that CloudFS itself writes back after a
sign-in. Anyone who can read the user's home directory, or a copy of it, can use
them.

## Requirements

1. **No long-lived credential in a plain-text file**, for users who choose the
   new mechanism. The current behaviour stays available and remains the default
   until a migration path exists.
1. **Same SQL surface.** `SCOPE` matching, `duckdb_secrets()`, `DROP SECRET` and
   `CREATE OR REPLACE` keep working. CloudFS's per-secret cache identity (#59)
   keeps distinguishing secrets.
1. **Refresh-token write-back.** CloudFS must be able to update the stored
   refresh token after a sign-in, in whichever storage the secret lives.
1. **Headless use.** Servers, CI runners and containers have no desktop session.
   The mechanism must work there, or fail with a clear message that names the
   alternative.
1. **Platforms.** Linux, macOS and Windows for the native builds. Wasm has no
   file system or keyring, so persistent secrets stay out of scope there.
1. **Build cost.** No dependency that the static vcpkg build cannot carry, and
   none that ties CloudFS to a desktop environment at load time.
1. **Testable in CI** without real keyrings or cloud accounts.
1. **DuckDB compatibility.** Use only public DuckDB APIs, and check them again
   for the DuckDB 2.0 work (#129).

## Options

### A. References instead of values (`*_ENV`, `*_FILE`)

Options such as `TOKEN_ENV 'CLOUDFS_VFS_TOKEN'` or
`PASSWORD_FILE '/run/secrets/sftp'` name where the value lives, and CloudFS
reads it on each use. The persistent secret then stores only the reference.

- **For:** small and portable, works headless and in containers (Docker and
  Kubernetes secrets are files or environment variables), and is easy to test.
  It needs no DuckDB API beyond what CloudFS already uses.
- **Against:** the value still sits somewhere, protected by whatever protects
  the variable or file. It does not cover the OAuth refresh token, which CloudFS
  has to write.

### B. A CloudFS secret storage backed by the OS keyring

DuckDB lets an extension register its own secret storage
(`SecretManager::LoadSecretStorage`, a `SecretStorage` subclass, like the
built-in `local_file`). A `keyring` storage would keep the secret's metadata
(type, scope, non-sensitive options) on disk, and the sensitive options in the
OS keyring: Keychain on macOS, Credential Manager on Windows, and the Secret
Service over D-Bus (libsecret) on Linux.

```sql
CREATE PERSISTENT SECRET s IN keyring (TYPE vfs, TOKEN '...');
SET default_secret_storage = 'keyring';  -- pragma: allowlist secret
```

- **For:** this is the protection users expect on a desktop. The refresh-token
  write-back can update the keyring entry.
- **Against:**
  - It needs three platform back ends, and on Linux a D-Bus session, which
    servers and containers usually lack (requirement 4: fall back to option A or
    fail clearly).
  - libsecret pulls GLib into the build (requirement 6), unless the Secret
    Service protocol is spoken directly.
  - Testing needs a fake keyring.

### C. Encrypt the values in the local file

A storage that encrypts the sensitive options with a key kept outside the file:
in an environment variable, a key file, or the keyring.

- **For:** works everywhere option A works, and keeps a single file.
- **Against:** the key needs a home. A key in the environment or in a file next
  to the secret moves the problem, it does not solve it. Key rotation and
  recovery become CloudFS's responsibility.

### D. External secret managers

Vault, AWS Secrets Manager, Azure Key Vault and Google Secret Manager, with the
secret storing a reference such as `TOKEN_REF 'vault:kv/cloudfs#token'`.

- **For:** central rotation and audit, which suits teams.
- **Against:**
  - It needs one client per manager, plus credentials to reach the manager.
  - Most users of a DuckDB extension do not run one.
  - Option A already covers managers that can export a value to a file or an
    environment variable (Vault Agent, the Kubernetes CSI driver).

## Recommendation

1. **Option A first.** It is small, testable, and covers servers, CI and
   containers. It belongs in its own issue, which must define which options get
   `_ENV`/`_FILE` forms and the error when the referenced value is missing.
1. **Option B next, for desktop users and OAuth refresh tokens.** It follows
   option A, once it is known whether DuckDB 2.0 keeps the `SecretStorage` API
   unchanged. It needs a design decision on the Linux back end (libsecret, or
   the D-Bus protocol directly).
1. **Options C and D not planned.** C adds key management without removing the
   key problem. D is reachable through A for the managers that matter.

## Open questions

- Should `PERSIST_TOKEN` default to `false` once option B exists for refresh
  tokens?
- Should a persistent secret that holds a plain-text credential print a warning
  when it is created?
