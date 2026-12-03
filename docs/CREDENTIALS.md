# Getting Credentials

Where each provider's credentials come from, with links to the vendor's own
instructions. Menu names and permission names below are quoted from those pages
as they read in November 2026; vendor consoles change, so follow the link when a
label does not match.

| Provider     | `TYPE`       | `PROVIDER`           | You need                                   |
| ------------ | ------------ | -------------------- | ------------------------------------------ |
| SharePoint   | `sharepoint` | `oauth`              | An app registration (recommended)          |
| SharePoint   | `sharepoint` | `client_credentials` | App registration + client secret + consent |
| OneDrive     | `onedrive`   | `oauth`              | An app registration (recommended)          |
| OneDrive     | `onedrive`   | `client_credentials` | App registration + client secret + consent |
| Google Drive | `gdrive`     | `service_account`    | A service account JSON key                 |
| Google Drive | `gdrive`     | `oauth`              | A "Desktop app" OAuth client ID            |
| Dropbox      | `dropbox`    | `oauth`              | An app key and app secret                  |
| SFTP         | `sftp`       | `keyfile` / `agent`  | An SSH key                                 |
| any of these | …            | `token`              | A bearer token you obtained yourself       |

## Microsoft: SharePoint and OneDrive

Both use Microsoft Graph and the Microsoft identity platform, so the setup is
the same.

### 1. Register an app

Follow
[How to register an app in Microsoft Entra ID](https://learn.microsoft.com/en-us/entra/identity-platform/quickstart-register-app):

1. Sign in to the [Microsoft Entra admin center](https://entra.microsoft.com).
1. Go to **Entra ID > App registrations** and select **New registration**.
1. Enter a name and choose the **Supported account types**.
1. Select **Register**.
1. On the app's **Overview** page, copy the **Application (client) ID**
   (`CLIENT_ID`) and the **Directory (tenant) ID** (`TENANT_ID`).

Other ways to find the tenant ID are in
[How to find your tenant ID](https://learn.microsoft.com/en-us/entra/fundamentals/how-to-find-tenant).

### 2a. Interactive login (`PROVIDER oauth`)

This is the
[OAuth 2.0 device authorization grant](https://learn.microsoft.com/en-us/entra/identity-platform/v2-oauth2-device-code):
the first access prints a URL and a code, and you sign in from any browser.

The device code flow is only available to public client applications, so enable
it on your app
([instructions](https://learn.microsoft.com/en-us/entra/identity-platform/scenario-desktop-app-configuration)):

1. Under **Manage**, select **Authentication**.
1. Under **Advanced settings**, for **Allow public client flows**, select
   **Yes**.
1. Select **Save**.

Then add delegated Microsoft Graph permissions under **API permissions**. Per
the Graph reference for
[listing](https://learn.microsoft.com/en-us/graph/api/driveitem-list-children?view=graph-rest-1.0)
and
[uploading](https://learn.microsoft.com/en-us/graph/api/driveitem-put-content?view=graph-rest-1.0)
files:

| To do | Least privileged delegated permission |
| ----- | ------------------------------------- |
| Read  | `Files.Read`                          |
| Write | `Files.ReadWrite`                     |

`Files.Read.All`, `Files.ReadWrite.All`, `Sites.Read.All` and
`Sites.ReadWrite.All` also work and reach files shared with you.

```sql
CREATE SECRET sp (
    TYPE sharepoint,
    PROVIDER oauth,
    TENANT_ID 'your-tenant-id',
    CLIENT_ID 'your-client-id'
);
```

Notes:

- **Use your own `CLIENT_ID`.** Without one, CloudFS falls back to Microsoft's
  Azure CLI application. Its Graph permissions are not yours to configure and an
  organization can block device code sign-in for it, so it may not work in your
  tenant.
- **Use your tenant ID, or `organizations`, for work and school accounts.** The
  default `TENANT_ID` is `common`.
- **The requested scope.** `sharepoint` asks for
  `https://graph.microsoft.com/.default` (the permissions granted to the app)
  and `onedrive` for `https://graph.microsoft.com/Files.ReadWrite`. To ask for
  something else, pass `OAUTH_SCOPE`, for example
  `OAUTH_SCOPE 'https://graph.microsoft.com/Files.Read'`. CloudFS always adds
  `offline_access`, without which Microsoft issues no refresh token.
- **`OAUTH_SCOPE`, not `SCOPE`.** `SCOPE` is DuckDB's own option: the path
  prefix the secret applies to (see [Storing secrets](#storing-secrets)). A
  Graph URL in `SCOPE` makes the secret match no `spfs://` or `odfs://` path.

### 2b. Unattended access (`PROVIDER client_credentials`)

This is the
[OAuth 2.0 client credentials flow](https://learn.microsoft.com/en-us/entra/identity-platform/v2-oauth2-client-creds-grant-flow):
the app signs in as itself, with no user. See also
[Get access without a user](https://learn.microsoft.com/en-us/graph/auth-v2-service).

Create a client secret
([instructions](https://learn.microsoft.com/en-us/entra/identity-platform/how-to-add-credentials)):

1. In **App registrations**, select your application.
1. Select **Certificates & secrets > Client secrets > New client secret**.
1. Add a description, pick an expiration and select **Add**.
1. Copy the secret **Value** now (`CLIENT_SECRET`). It is never shown again.

Grant application permissions:

1. On the **API permissions** page, choose **Add a permission**.
1. Select **Microsoft Graph**, then **Application permissions**.
1. Add the permissions and have an administrator grant consent. Application
   permissions always require administrator consent.

| To do | Least privileged application permission |
| ----- | --------------------------------------- |
| Read  | `Files.Read.All`                        |
| Write | `Files.ReadWrite.All`                   |

`Sites.Read.All` and `Sites.ReadWrite.All` also work. To limit the app to
specific sites, use `Sites.Selected` and assign the app a role on each site as
described in the
[selected permissions overview](https://learn.microsoft.com/en-us/graph/permissions-selected-overview);
consent alone grants nothing with that permission.

```sql
CREATE SECRET sp (
    TYPE sharepoint,
    PROVIDER client_credentials,
    TENANT_ID 'your-tenant-id',
    CLIENT_ID 'your-client-id',
    CLIENT_SECRET 'your-client-secret'
);
```

Notes:

- `TENANT_ID` must be your tenant's ID or domain name; `common` does not apply
  to this flow.
- The scope defaults to `https://graph.microsoft.com/.default`, the only form
  this flow accepts; `OAUTH_SCOPE` changes it.
- This flow reaches organizational data only. It does not work for personal
  Microsoft accounts (OneDrive personal); use `oauth` or `token` there.
- There is no signed-in user, so `odfs://me/...` does not apply: name the drive
  owner, as in `odfs://alice@contoso.com/Documents/`.
- Microsoft recommends certificates over client secrets for production. CloudFS
  supports client secrets only.

### 2c. A token you already have (`PROVIDER token`)

Any valid Microsoft Graph access token works. The secret takes `TOKEN` only. The
Azure CLI
[documents](https://learn.microsoft.com/en-us/cli/azure/account?view=azure-cli-latest#az-account-get-access-token)
this command for Graph:

```bash
az account get-access-token --resource-type ms-graph
```

The token is valid for at most 60 minutes and carries whatever Graph permissions
the Azure CLI application has for your account, which may not include file
access in your tenant.

## Google Drive

Enable the Google Drive API in your Google Cloud project first:
[Enable Google Workspace APIs](https://developers.google.com/workspace/guides/enable-apis)
(**APIs & Services > Library**, select the API, click **Enable**).

### Service account (`PROVIDER service_account`)

Follow
[Create access credentials](https://developers.google.com/workspace/guides/create-credentials):

1. In the Google Cloud console, go to **IAM & Admin > Service Accounts** and
   select your project.
1. Click **Create service account**, enter a name, and finish.
1. Note the service account's email address.
1. Open the service account, go to the **Keys** tab, and select **Add key >
   Create new key**.
1. Select **JSON** and click **Create**. The downloaded file is the only copy of
   the key.

Give the service account access to your data by sharing the folder or file with
its email address, exactly as you would share with a person, or by adding it as
a member of a shared drive.

```sql
CREATE SECRET gd (
    TYPE gdrive,
    PROVIDER service_account,
    KEY_JSON '<contents of the downloaded JSON file>'
);
```

Notes:

- **Writing requires a shared drive.** Google states that service accounts
  "don't have storage quota and can't own files. Instead, they must upload files
  and folders into shared drives". A service account can read a folder in
  someone's My Drive that was shared with it, but cannot create files there.
- Domain-wide delegation (impersonating a user) is not supported by CloudFS.

### Interactive login (`PROVIDER oauth`)

CloudFS uses Google's
[OAuth 2.0 flow for desktop apps](https://developers.google.com/identity/protocols/oauth2/native-app)
with a loopback redirect and PKCE: you open a URL in a browser, sign in, and
Google redirects the browser to a short-lived listener on `127.0.0.1` that
CloudFS opened for the occasion.

1. Configure the OAuth consent screen for your project:
   [Configure OAuth consent](https://developers.google.com/workspace/guides/configure-oauth-consent).
1. Create an OAuth client ID as described in
   [Create access credentials](https://developers.google.com/workspace/guides/create-credentials#desktop-app):
   on the **Clients** page click **Create client** and select the **Desktop
   app** application type. Other client types are rejected with
   `redirect_uri_mismatch`.
1. Copy the client ID and the client secret. `CLIENT_ID` is required;
   `CREATE SECRET` fails without it.

```sql
CREATE PERSISTENT SECRET gd (
    TYPE gdrive,
    PROVIDER oauth,
    CLIENT_ID '<client-id>.apps.googleusercontent.com',
    CLIENT_SECRET '<client-secret>'
);
```

The first query against `gdfs://` prints the authorization URL on stderr and
waits up to five minutes for you to finish in the browser.

Notes:

- **The browser must reach `127.0.0.1` on the machine running DuckDB.** On a
  remote machine, set a fixed port with `REDIRECT_PORT 8085` and forward it
  (`ssh -L 8085:127.0.0.1:8085 host`) before opening the URL locally. Without
  `REDIRECT_PORT`, a free port is picked for each login.
- **Refresh tokens of apps in "Testing" expire after 7 days.** Google states
  that a project "with an OAuth consent screen configured for an external user
  type and a publishing status of "Testing" is issued a refresh token expiring
  in 7 days"
  ([Using OAuth 2.0](https://developers.google.com/identity/protocols/oauth2#expiration)).
  Expect to sign in again weekly unless the app is internal to your organization
  or published.
- **CloudFS asks for full Drive access**
  (`https://www.googleapis.com/auth/drive`), with this login and with service
  accounts. The scope is fixed: narrower Drive scopes such as `drive.file` (only
  files the app created or was given) or `drive.readonly` cannot be requested.
- Google shows an "unverified app" warning for apps that request Drive access
  and have not completed its verification process.
- Google's device flow ("enter this code on another device") is not used because
  it
  [does not allow the Drive scope](https://developers.google.com/identity/protocols/oauth2/limited-input-device).

### A token you already have (`PROVIDER token`)

Any access token with a Drive scope works. With the Google Cloud CLI:

```bash
gcloud auth login --enable-gdrive-access
gcloud auth print-access-token
```

See the reference for
[`gcloud auth login`](https://docs.cloud.google.com/sdk/gcloud/reference/auth/login)
and
[`gcloud auth print-access-token`](https://docs.cloud.google.com/sdk/gcloud/reference/auth/print-access-token).
Access tokens are short-lived, typically one hour.

## Dropbox

### Create an app

Follow the
[Dropbox quick start](https://docs.dropboxapi.com/dropbox-api/docs/get-started/quick-start):

1. In the [Developer Console](https://www.dropbox.com/developers/console/apps),
   click **Create app**.
1. Choose **Scoped access**, then **App folder** or **Full Dropbox**.
1. Name the app and click **Create app**.
1. On the **Permissions** tab, enable the scopes below and click **Save
   changes**.

| To do         | Scope                 |
| ------------- | --------------------- |
| List and stat | `files.metadata.read` |
| Read content  | `files.content.read`  |
| Write content | `files.content.write` |

Enable scopes before authorizing: changes do not apply to tokens that were
already issued.

The **App key** (`APP_KEY`) and **App secret** (`APP_SECRET`) are on the app's
**Settings** tab; click **Reveal app secret** to see the secret
([Developer Console guide](https://docs.dropboxapi.com/dropbox-api/docs/get-started/tutorial/app-console)).

### Interactive login (`PROVIDER oauth`)

`APP_KEY` and `APP_SECRET` are both required; `CREATE SECRET` fails without
them.

```sql
CREATE SECRET dbx (
    TYPE dropbox,
    PROVIDER oauth,
    APP_KEY 'your-app-key',
    APP_SECRET 'your-app-secret'
);
```

On first access CloudFS prints an authorization URL. Open it, approve the app,
and paste the code Dropbox shows back into the terminal. This is the code flow
without a redirect URI, with `token_access_type=offline` so that a refresh token
is returned ([OAuth guide](https://docs.dropboxapi.com/dropbox-api/docs/oauth)).
It is not the PKCE variant: the code is exchanged with `APP_SECRET`. Because the
code is read from standard input, this provider needs an interactive terminal;
see [Clients without a terminal](#clients-without-a-terminal).

### A token you already have (`PROVIDER token`)

On the app's **Settings** tab, in the **OAuth 2** section, click **Generate
access token**. The token works for your own account only and is short-lived
(Dropbox's documented example is 4 hours).

## SFTP

| `PROVIDER` | Options                             | Notes                                |
| ---------- | ----------------------------------- | ------------------------------------ |
| `keyfile`  | `KEY_PATH`, `PASSPHRASE` (optional) | Path to a private key file           |
| `agent`    | none                                | Uses the running `ssh-agent`         |
| `password` | `PASSWORD`                          | Prefer a key where the server allows |

Every provider also accepts:

| Option | Meaning                                                                                                                 |
| ------ | ----------------------------------------------------------------------------------------------------------------------- |
| `USER` | The user for URLs that name none: `sftp://host/path`. A user in the URL (`sftp://me@host/path`) takes precedence.       |
| `HOST` | The only host the secret is sent to. A URL naming another host fails instead of offering this secret's key or password. |

and the host key options below.

Generate a key pair with [`ssh-keygen`](https://man.openbsd.org/ssh-keygen) (it
creates an Ed25519 key by default) and install the public key on the server. For
`agent`, start [`ssh-agent`](https://man.openbsd.org/ssh-agent) and add the key
with `ssh-add`; CloudFS finds the agent through `SSH_AUTH_SOCK`.

```sql
CREATE SECRET s (TYPE sftp, PROVIDER keyfile, KEY_PATH '/home/me/.ssh/id_ed25519',
                 USER 'me', HOST 'server.example.com');
SELECT * FROM 'sftp://server.example.com/data/file.parquet';
```

`KEY_PATH` may contain any character, `:` included
(`C:\Users\me\.ssh\id_ed25519`). The public key is derived from the private one,
so `<KEY_PATH>.pub` does not have to exist; when it does, it is used.

### Host key verification

Before sending a key or password, CloudFS checks that the server is the one you
expect, the way `ssh` does. A server whose key is unknown, or different from the
one on record, is refused: the error shows the key it presented (algorithm and
SHA256 fingerprint) and how to trust it.

| Option                 | Meaning                                                                                                           |
| ---------------------- | ----------------------------------------------------------------------------------------------------------------- |
| `KNOWN_HOSTS`          | An OpenSSH `known_hosts` file to check the key against. Default: `~/.ssh/known_hosts`.                            |
| `HOST_KEY_FINGERPRINT` | The key's fingerprint, `SHA256:<base64>` as `ssh-keygen -lf` prints it. When set, `known_hosts` is not consulted. |
| `HOST_KEY_CHECK`       | `strict` (default) or `off`. `off` accepts any server: insecure, for throwaway test servers only.                 |

If you already connect to the server with `ssh`, its key is in
`~/.ssh/known_hosts` and nothing needs to be done. Otherwise, get the
fingerprint from the server's administrator, or on the server itself:

```bash
ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub
# 256 SHA256:yR3k...Qx8 root@server (ED25519)
```

and pin it in the secret:

```sql
CREATE SECRET s (TYPE sftp, PROVIDER keyfile, KEY_PATH '/home/me/.ssh/id_ed25519',
                 HOST 'server.example.com', HOST_KEY_FINGERPRINT 'SHA256:yR3k...Qx8');
```

Or add the server to a `known_hosts` file. `ssh-keyscan` fetches the key over
the network without checking it, so compare its fingerprint with the one above
before trusting it:

```bash
ssh-keyscan -p 2222 server.example.com > /tmp/server.keys
ssh-keygen -lf /tmp/server.keys          # compare with the server's fingerprint
cat /tmp/server.keys >> ~/.ssh/known_hosts
```

Entries for a port other than 22 are written `[host]:port`, as `ssh` does;
hashed host names (`HashKnownHosts yes`) are understood. When the server's key
changes on purpose, remove the old entry with
`ssh-keygen -R '[server.example.com]:2222'` and add the new one, or update
`HOST_KEY_FINGERPRINT`. Certificates (`@cert-authority`) are not supported.

## VFS agent

The token is whatever you start `cloudfs-agent` with:

```bash
./cloudfs-agent --token 'choose-a-long-random-string' --port 8765 --root /data
```

It listens on `127.0.0.1` unless given `--bind`; an agent on another machine
needs `--bind` and `--tls` (below), or an SSH tunnel to its loopback port.

```sql
CREATE SECRET v (TYPE vfs, TOKEN 'choose-a-long-random-string');
```

| Option    | Required | Meaning                                                                                               |
| --------- | -------- | ----------------------------------------------------------------------------------------------------- |
| `TOKEN`   | yes      | The agent's `--token`.                                                                                |
| `CA_CERT` | no       | Path of a PEM file with the certificate(s) to trust for `vfs+tls://`, instead of the system CA store. |

**An agent with its own certificate.** Started with `--tls`, the agent serves
`vfs+tls://`. If its certificate is self-signed or issued by a private CA, point
`CA_CERT` at the agent's certificate (self-signed) or at the CA's:

```bash
openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes \
  -days 365 -subj /CN=my-agent -addext subjectAltName=DNS:my-agent.example \
  -keyout agent.key -out agent.pem
./cloudfs-agent --token '...' --tls --cert agent.pem --key agent.key \
  --bind 0.0.0.0 --port 8766 --root /data
```

```sql
CREATE SECRET v (TYPE vfs, TOKEN '...', CA_CERT '/path/to/agent.pem',
                 SCOPE 'vfs+tls://my-agent.example:8766');
SELECT * FROM 'vfs+tls://my-agent.example:8766/data/file.csv';
```

The certificate's subject alternative name must match the host in the URL. The
file is checked when the secret is created, and is used only for that secret's
agents. Certificate verification cannot be turned off.

## Storing secrets

- **Several accounts of one type.** Give each secret a `SCOPE` (a URL prefix);
  the secret with the longest matching scope is used for a path.

  ```sql
  CREATE SECRET a (TYPE vfs, TOKEN '...', SCOPE 'vfs://host-a:8765');
  CREATE SECRET b (TYPE vfs, TOKEN '...', SCOPE 'vfs://host-b:8765');
  ```

- **Persistent secrets.** `CREATE PERSISTENT SECRET` saves the secret under
  `~/.duckdb/stored_secrets` **unencrypted**; see
  [Persistent secrets on disk](#persistent-secrets-on-disk) for what that
  exposes and how to limit it.

- **OAuth refresh tokens.** For a persistent `oauth` secret, CloudFS also saves
  the refresh token it receives at login, so later sessions do not ask you to
  sign in again. To keep that token out of the file, add `PERSIST_TOKEN false`;
  you then sign in once per session.

- **CLI history.** `CREATE SECRET` statements typed in the DuckDB shell are
  saved in its history file in plain text.

## Token lifecycle and revocation

This section covers the `oauth` providers, which sign in as a user. The other
providers have no sign-in to repeat:

- `client_credentials` (SharePoint, OneDrive) and `service_account` (Google
  Drive) request a new access token from the stored credentials whenever one is
  needed, without a prompt. They stop working when the client secret expires or
  is deleted, or when the service account key is deleted.
- `PROVIDER token` cannot be renewed. When the token expires, queries fail with
  the provider's 401 error until you replace the secret with a new token.

### How CloudFS renews a token

At the first query that needs it, an `oauth` secret signs in (device code,
browser redirect or pasted code, as described for each provider above). Sign-in
returns a short-lived access token and a refresh token. From then on:

- **Within 5 minutes of the access token's expiry**, the next request refreshes
  it. A refresh is a single HTTPS request to the provider; it never prompts.
- **If the refresh fails while the access token is still valid**, CloudFS keeps
  using that token and tries to refresh again on the next request.
- **If the refresh fails and the access token has expired** (the refresh token
  was revoked or has expired, or the provider cannot be reached), CloudFS prints
  the reason on stderr, for example
  `[cloudfs sharepoint] The access token expired and could not be refreshed: sharepoint refresh: invalid_grant — AADSTS70008: ...`,
  followed by `You need to sign in again.`, and starts a new interactive sign-in
  in the middle of the query, as at first use. If that sign-in fails or times
  out, the query fails with an error that names both causes.
- **A persistent secret keeps the refresh token** (unless
  `PERSIST_TOKEN false`), so a new DuckDB process refreshes instead of signing
  in. When the provider issues a new refresh token, CloudFS writes it back to
  the secret.

### How long tokens last

| Provider             | Access token                                                                                                                        | Refresh token                                                                                                                                                                                                                                                                             |
| -------------------- | ----------------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| SharePoint, OneDrive | 60 to 90 minutes by default ([Microsoft](https://learn.microsoft.com/en-us/entra/identity-platform/access-tokens#token-lifetime))   | 90 days, renewed at each use. Revoked earlier when the user changes a password (for password sign-ins), or the user or an administrator revokes the user's sessions ([Microsoft](https://learn.microsoft.com/en-us/entra/identity-platform/refresh-tokens)).                              |
| Google Drive         | About an hour (the `expires_in` of the token response)                                                                              | Until revoked, except: 7 days for apps in "Testing"; ends when unused for six months, when the account holds more than 100 refresh tokens for the same client (the oldest is dropped), or by admin policy ([Google](https://developers.google.com/identity/protocols/oauth2#expiration)). |
| Dropbox              | A few hours (the `expires_in` of the token response; [Dropbox](https://docs.dropboxapi.com/dropbox-api/docs/oauth) gives no figure) | Long-lived: "a user's approval remains valid until explicitly revoked" ([Dropbox](https://docs.dropboxapi.com/dropbox-api/docs/oauth)).                                                                                                                                                   |

### Switching account, removing a stored token, revoking access

- **Sign in as someone else.** Replace the secret:
  `CREATE OR REPLACE PERSISTENT SECRET sp (TYPE sharepoint, ...)`. The new
  secret holds no refresh token, so its first query signs in. In the same DuckDB
  process, a secret recreated under the same name with exactly the same options
  keeps the tokens already obtained; change an option, use another name, or
  start a new process to force a new sign-in.

- **Remove the stored refresh token.** `DROP PERSISTENT SECRET sp` deletes the
  secret file and the token in it. `CREATE OR REPLACE PERSISTENT SECRET` with
  the same options writes a new file without the token. To never store it, add
  `PERSIST_TOKEN false`.

- **Revoke CloudFS's access at the provider.** This invalidates the refresh
  token wherever it was copied:

  - Microsoft work or school accounts: an administrator reviews and revokes the
    app's permissions in the
    [Microsoft Entra admin center](https://learn.microsoft.com/en-us/entra/identity/enterprise-apps/manage-application-permissions)
    (**Entra ID > Enterprise apps > All applications**, the app,
    **Permissions**), and can revoke the user's refresh tokens. Personal
    Microsoft accounts:
    [account.live.com/consent/Manage](https://account.live.com/consent/Manage).
  - Google: the **Third-party apps & services** page of the Google Account
    ([View your linked apps](https://myaccount.google.com/linkedapps?filters=3);
    [instructions](https://support.google.com/accounts/answer/3466521)).
  - Dropbox: **Settings > Apps**, the arrow beside the app, **Disconnect**
    ([instructions](https://help.dropbox.com/integrations/third-party-apps)).

  After revocation, the access token CloudFS already holds may keep working
  until it expires; the next refresh then fails with `invalid_grant` and CloudFS
  asks you to sign in again, which asks for consent again.

- **Cached metadata.** CloudFS caches file metadata (never contents) per secret.
  A secret replaced with other options gets a fresh cache; otherwise,
  `SELECT cloudfs_clear_cache()` empties it. Clearing the cache does not sign
  you out.

## Clients without a terminal

The interactive sign-ins print their instructions on the **standard error of the
process running DuckDB**, then wait: up to the device code's lifetime for
SharePoint and OneDrive (set by Microsoft, typically 15 minutes), 5 minutes for
the Google redirect. Dropbox reads the pasted code from **standard input**.

That works in the `duckdb` shell and in a script started from a terminal. It
does not in clients that do not show the process's stderr: in Jupyter the
message goes to the terminal or log of the kernel, not to the notebook; DBeaver,
other GUI tools, and services show nothing. The query then seems to hang until
the sign-in times out. Dropbox fails at once with
`No authorization code provided` when standard input is closed, and waits
indefinitely when it is open but nobody types.

For those clients, either:

- **use a provider that never prompts**: `client_credentials` for SharePoint and
  OneDrive work or school data, `service_account` for Google Drive, or `token`
  for any provider (short-lived; you replace it yourself); or

- **sign in once from a terminal** with a persistent secret, then use it from
  the other client:

  ```sql
  -- In the duckdb shell, in a terminal, as the same OS user:
  LOAD cloudfs;
  CREATE PERSISTENT SECRET sp (TYPE sharepoint, PROVIDER oauth,
      TENANT_ID 'your-tenant-id', CLIENT_ID 'your-client-id');
  SELECT count(*) FROM ls('spfs://contoso.sharepoint.com/sites/Team/Shared Documents/');
  -- sign in as prompted; the refresh token is now stored in the secret
  ```

  Any DuckDB client of the same OS user that uses the same `secret_directory`
  (default `~/.duckdb/stored_secrets`) and loads CloudFS finds the secret and
  refreshes silently. Use the same DuckDB version in both. If the refresh token
  later stops working (see [How long tokens last](#how-long-tokens-last)), the
  other client would prompt where nobody sees it: run the query in the terminal
  again.

## Persistent secrets on disk

A persistent secret is written by DuckDB, not by CloudFS, to
`<secret_directory>/<name>.duckdb_secret`. The directory defaults to
`~/.duckdb/stored_secrets` and can be changed with `SET secret_directory`.

- **No encryption.** The file holds every option in the clear.
  `duckdb_secrets()` shows `redacted` for the sensitive ones, but that applies
  only to what it prints, not to the file.
- **Permissions.** DuckDB creates the file with mode `0600` (owner read/write).
  The directories above it get your umask, typically `0755`.
- **Who can read it.** Your user and root can read it. So can anything that
  copies your home directory: backups, file sync, a container image or volume
  that includes it, a support bundle.

### What each secret stores

| Secret                                        | Stored in the clear                                                      | How long it is useful to whoever reads it                           |
| --------------------------------------------- | ------------------------------------------------------------------------ | ------------------------------------------------------------------- |
| `vfs`                                         | `TOKEN`                                                                  | Until the agent is restarted with another `--token`                 |
| `sftp`, `PROVIDER password`                   | `PASSWORD`                                                               | Until the account password changes                                  |
| `sftp`, `PROVIDER keyfile`                    | `KEY_PATH` (a path, not the key) and `PASSPHRASE` if given               | With the key file, until the key is removed from the server         |
| `sftp`, `PROVIDER agent`                      | Nothing secret                                                           | —                                                                   |
| `gdrive`, `PROVIDER service_account`          | `KEY_JSON`: the whole key file, private key included                     | Until the key is deleted in Google Cloud                            |
| `sharepoint`/`onedrive`, `client_credentials` | `CLIENT_SECRET`                                                          | Until the client secret expires or is deleted                       |
| `oauth` (any provider)                        | `CLIENT_SECRET`/`APP_SECRET` if given, and the refresh token (see below) | The refresh token: until revoked or unused for the provider's limit |
| `PROVIDER token` (any provider)               | `TOKEN`                                                                  | Until the token expires (usually within hours)                      |

For a persistent `oauth` secret, CloudFS rewrites the secret after each sign-in
to add the refresh token, unless the secret has `PERSIST_TOKEN false`. Treat a
leaked refresh token like a leaked password: revoke the app's access in the
account's security settings at the provider, which invalidates the token.

### Reducing the exposure

- **Prefer temporary secrets.** A plain `CREATE SECRET` lives only for the
  session and is never written to disk. Put the statement in a script that reads
  the value from the environment or a secret manager, instead of persisting it.
- **Disable persistence where it is not needed.** With
  `SET allow_persistent_secrets = false` (for example in a shared or server
  deployment), `CREATE PERSISTENT SECRET` fails with "Persistent secrets are
  disabled"; turning it back on takes a restart.
- **OAuth.** Keep `PERSIST_TOKEN false` on machines you do not control. You then
  sign in once per session.
- **SFTP.** Use `PROVIDER agent` or `keyfile` rather than `password`. With
  `keyfile`, the key stays in its own file (keep it `0600`); avoid putting its
  `PASSPHRASE` in a persistent secret, and prefer `agent` for a key that has
  one. Restrict the key on the server: a dedicated account, and `from=` or
  `command=` options in `authorized_keys`.
- **VFS.** Generate a long random `--token` per agent, and change it, along with
  the secret, when a machine that held it is retired or shared.
- **Google service accounts.** Grant the account only the folders it reads.
  Rotate its key, and delete old keys in Google Cloud.
- **The files themselves.** Keep `~/.duckdb` out of backups and images that
  leave the machine, or give it `chmod 700`. Delete secrets you no longer use
  with `DROP PERSISTENT SECRET`, which also removes the file.

Storing secrets in an OS keyring or a secret manager is not supported yet. The
requirements for it are in
[secret-storage-proposal.md](secret-storage-proposal.md).
