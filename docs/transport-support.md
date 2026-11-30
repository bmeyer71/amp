# Transport support matrix

This matrix reflects the transport surface implemented in AMP today.

| Transport | Status | Notes |
| --- | --- | --- |
| `rsync` | Supported for configuration validation and sync transport | Uses the system `rsync` binary for remote or local copy sources, supports ordered peer source lists, preserves partial artifact downloads across retries, and can redownload a package artifact from scratch after a post-download size or SHA256 mismatch when `network.artifact_integrity_retry_count` is set. |
| `https` | Supported for configuration validation and sync transport | Sync support covers Release metadata, binary `Packages`, optional source `Sources`, and referenced artifacts, including retry-time resume from partial temp files when the upstream honors HTTP range requests plus full artifact redownloads after post-download size or SHA256 mismatches when `network.artifact_integrity_retry_count` is set. |
| `http` | Supported for configuration validation and sync transport | Sync support covers Release metadata, binary `Packages`, optional source `Sources`, and referenced artifacts, including retry-time resume from partial temp files when the upstream honors HTTP range requests plus full artifact redownloads after post-download size or SHA256 mismatches when `network.artifact_integrity_retry_count` is set. |
| `file` | Supported for configuration validation and sync transport | Uses local filesystem paths or `file://` URLs and supports the same metadata/artifact flow as remote transports, including full artifact redownloads after post-download size or SHA256 mismatches when `network.artifact_integrity_retry_count` is set. |
| `ftp` | Deferred | Not planned for v1 without a dedicated support and security review. |
| `sftp` | Deferred | Not planned for v1 without stronger operational justification. |

## Single-node assumption

The current runtime is intentionally single-node. Locking, storage access, and database initialization are implemented behind interfaces so later phases can replace or extend them without changing the CLI contract.

## Current sync limitations

1. Signature verification requires an explicit per-mirror trusted keyring and `gpgv` binary configuration.
2. FTP and SFTP are still deferred.
3. Mirror planning still parses package indexes in-process today, so very large mirrors may still benefit from narrower component and architecture scopes while broader sync hardening lands.
