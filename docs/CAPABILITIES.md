# Capability matrix

What each backend actually does, read off the code rather than off intent. Every
row names where the value lives, and every cell carries how far it has been
verified.

Evidence levels:

| Level     | Meaning                                            |
| --------- | -------------------------------------------------- |
| **live**  | Exercised end to end in CI against a real server   |
| **unit**  | Covered by a unit test of the shared code path     |
| **built** | Compiles and is reachable, but no test executes it |
| **n/a**   | Not applicable to this provider                    |

Only `vfs://` has a live backend in CI (`test/test_suite.py`, run by the
`vfs-integration` job). For the five others, "built" is the honest ceiling until
#55 adds HTTP contract fixtures. Do not read "built" as "works".

## Declared capabilities

Source: the `Capabilities()` override in each
`src/include/providers/*_backend.hpp`. These are the only fields that exist, and
each has a reader in `CloudFileSystem` — see `ProviderCapabilities` in
`src/include/core/cloud_backend.hpp`.

| Capability                 | SharePoint | OneDrive | Google Drive | Dropbox | SFTP   | VFS     |
| -------------------------- | ---------- | -------- | ------------ | ------- | ------ | ------- |
| `supports_recursive_list`  | false      | false    | false        | true    | false  | true    |
| `needs_total_size_upfront` | true       | true     | false        | false   | false  | false   |
| `upload_chunk_alignment`   | 320 KiB    | 320 KiB  | 256 KiB      | 1 B     | 1 B    | 1 B     |
| `min_upload_chunk`         | 320 KiB    | 320 KiB  | 256 KiB      | 1 B     | 1 B    | 1 B     |
| `max_upload_chunk`         | 60 MiB     | 60 MiB   | 256 MiB      | 150 MiB | 32 MiB | 128 MiB |

Readers:

- `supports_recursive_list` → `CloudFileSystem::Glob`. When false, a recursive
  glob walks the tree with `ListFolder`; the result is the same, the number of
  requests is not.
- `needs_total_size_upfront` → `CloudFileSystem::OpenFile`, which spools the
  write to a temporary file so the total length is known before the first chunk.
- The three chunk fields → `CloudFileSystem::AlignedChunkSize`.

## Operations

| Operation                  | SharePoint | OneDrive | Google Drive | Dropbox | SFTP  | VFS  |
| -------------------------- | ---------- | -------- | ------------ | ------- | ----- | ---- |
| `ls()` / `stat()` / `du()` | built      | built    | built        | built   | built | live |
| Range reads                | built      | built    | built        | built   | built | live |
| Glob                       | built      | built    | built        | built   | built | live |
| `COPY TO` (write)          | built      | built    | built        | built   | built | live |
| `DeleteItem`               | built      | built    | built        | built   | built | live |
| `CreateFolder`             | built      | built    | built        | built   | built | live |
| `MoveItem`                 | built      | built    | built        | built   | built | live |
| `ListFolderRecursive`      | n/a        | n/a      | n/a          | built   | n/a   | live |
| Pre-authenticated reads    | built      | built    | n/a          | built   | n/a   | n/a  |

`ListFolderRecursive` is `n/a` where `supports_recursive_list` is false: the
method is never called there, so the base-class walk in `ICloudBackend` is what
runs.

SFTP `MoveItem` onto an existing file (what `COPY ... TO` does by default: it
writes `tmp_<name>` and renames it over `<name>`) uses OpenSSH's
`posix-rename@openssh.com` extension, which replaces the file atomically, when
both libssh2 (1.11.1 or later) and the server support it. Otherwise the existing
file is first renamed to `.<name>.cloudfs-old-<random>`, the new one is renamed
into place and the old one is removed. Between the two renames `<name>` does not
exist, so a reader at that moment gets "not found". If the second rename fails,
the old file is moved back; if that fails too, the error says where it is.

"Pre-authenticated reads" means the backend hands `CloudFileSystem` a URL that
carries its own credential (`@microsoft.graph.downloadUrl`, Dropbox
`get_temporary_link`). Google Drive, SFTP and VFS read through the API instead.

## Not supported anywhere

- **Delta Lake and Iceberg.** No such code exists in `src/`.
- **Server-side copy.** `CopyItem` existed on the interface and in five backends
  but had no caller; it was removed rather than left as an unreachable claim.
  The git history holds the implementations if a caller is ever written.
- **Random-access writes.** A file is uploaded as it is written and becomes
  visible when closed.

## Keeping this honest

A `ProviderCapabilities` field with no reader describes nothing and goes stale
unnoticed — that is how `supports_range_reads`, `supports_resumable_uploads` and
`supports_server_side_copy` survived for two releases while being read by
nobody. Add the code that acts on a flag before adding the flag, and update this
table in the same change.
