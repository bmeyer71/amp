# `amp.toml` configuration reference

AMP is still authored from TOML, but the **effective configuration is now stored canonically in SQLite** after the first import/bootstrap. In the default legacy flow, `amp.toml` starts as the initial seed file and is imported into the DB on first use. After that:

1. CLI commands load the effective config from the DB.
2. Manual edits to the TOML file are ignored until you explicitly run `amp config import` or `amp config sync --from-file`.
3. `amp config export` or `amp config sync --to-file` writes the canonical DB-backed config document back to TOML.

AMP also supports a smaller bootstrap file with a `[bootstrap]` section that points at the canonical DB and optional seed/export file paths, but the default `amp init` flow still writes a full `amp.toml` seed file.

The two setup commands use that model differently:

1. `amp init` writes a single starter `amp.toml` and is the more manual path.
2. `amp install` writes both a bootstrap file and a full seed/export config, then adds deployment-oriented scaffolding on top of the same canonical config flow.

Keep credentials such as SMTP passwords in private deployment configuration, not in source code.
Restrict access to any seed or exported TOML files and canonical SQLite databases that store those credentials.
Keep private signing keys and deployment files outside version control.
For local development, the repository ignores root-level `amp.toml`, `var/amp/`, `.env`, and `.env.local`.

## The default `amp.toml`

Running `amp init --config ./amp.toml` generates this starter file:

```toml
version = 1

[paths]
data_root = "./var/amp"
database_path = "./var/amp/state/amp.db"
pool_path = "./var/amp/pool"
publish_path = "./var/amp/publish"
log_path = "./var/amp/logs"
temp_path = "./var/amp/tmp"
backup_path = "./var/amp/backups"

[backup]
retention_count = 3

[network]
connect_timeout = 10
read_timeout = 300
retry_count = 3
artifact_integrity_retry_count = 0
backoff_seconds = 2
parallelism = 4
verify_tls = true
user_agent = "amp/0.1.0"

[logging]
level = "INFO"
format = "text"
destination = "stderr"
file_path = "./var/amp/logs/amp.log"
redact_fields = ["password", "token", "secret", "passphrase", "authorization", "proxy"]
correlation_ids = true
per_step_verbosity = true

[integrity]
checksum_enforcement = true
wal_mode = true
foreign_keys = true
busy_timeout_ms = 5000
lock_ttl_seconds = 600
recovery_policy = "manual"

[signing]
enabled = false
key_id = ""
gpg_binary = "gpg"
# home_dir = "/path/to/gnupg"

[api]
enabled = false
host = "127.0.0.1"
port = 8081

[deployment]
user_systemd_dir = "~/.config/systemd/user"
api_service_name = "amp-api.service"
automation_service_name = "amp-automation.service"
automation_timer_name = "amp-automation.timer"
automation_timer_frequency = "daily"
automation_timer_time = "03:00:00"
# automation_timer_on_calendar = "*-*-* *:15:00"
automation_timer_persistent = true
logrotate_service_name = "amp-logrotate.service"
logrotate_timer_name = "amp-logrotate.timer"
logrotate_timer_on_calendar = "daily"
logrotate_timer_persistent = true
logrotate_config_path = "./amp-logrotate.conf"
logrotate_retention_days = 14
automation_script_path = "./amp-automation.sh"
nginx_example_path = "./amp-nginx.conf"
nginx_server_name = "repo.example.com"
nginx_protocol = "https"

# Optional email alerts on command failures:
# [alerts.email]
# enabled = true
# host = "smtp.example.com"
# port = 587
# from_address = "amp@example.com"
# to_addresses = ["ops@example.com"]
# username = "amp@example.com"
# password = "app-password"
# starttls = true
# subject = "AMP error report"
#
# Example mirror definition:
# [mirrors.debian]
# suite = "bookworm"
# components = ["main"]
# architectures = ["amd64"]
# verify_signatures = false
# trusted_keyring = "/path/to/mirror-archive-keyring.gpg"
# include_sources = false
# transport = "rsync"
# [[mirrors.debian.sources]]
# url = "rsync://mirror.example.org/debian"
```

## What each default section means

| Section | Purpose | Default keys |
| --- | --- | --- |
| `version` | File format version for AMP config parsing and validation. | `1` |
| `[paths]` | Where AMP stores state, package pool content, published output, logs, temp files, and backups. | `data_root`, `database_path`, `pool_path`, `publish_path`, `log_path`, `temp_path`, `backup_path` |
| `[backup]` | How many automatic metadata backups AMP keeps in `paths.backup_path`. | `retention_count` |
| `[network]` | Global network behavior for mirrors. | `connect_timeout`, `read_timeout`, `retry_count`, `artifact_integrity_retry_count`, `backoff_seconds`, `parallelism`, `verify_tls`, `user_agent` |
| `[logging]` | Human/machine log output and redaction behavior. | `level`, `format`, `destination`, `file_path`, `redact_fields`, `correlation_ids`, `per_step_verbosity` |
| `[integrity]` | SQLite/runtime integrity and lock behavior. | `checksum_enforcement`, `wal_mode`, `foreign_keys`, `busy_timeout_ms`, `lock_ttl_seconds`, `recovery_policy` |
| `[signing]` | Publication signing behavior. | `enabled`, `key_id`, `gpg_binary`, `home_dir` |
| `[api]` | API listener defaults plus the toggle that controls whether AMP generates the user API service and API Nginx block. | `enabled`, `host`, `port` |
| `[deployment]` | User-scoped systemd, log rotation, automation script/timer, and generated Nginx example defaults. | `user_systemd_dir`, `api_service_name`, `automation_service_name`, `automation_timer_name`, `automation_timer_frequency`, `automation_timer_time`, `automation_timer_on_calendar`, `automation_timer_persistent`, `logrotate_service_name`, `logrotate_timer_name`, `logrotate_timer_on_calendar`, `logrotate_timer_persistent`, `logrotate_config_path`, `logrotate_retention_days`, `automation_script_path`, `nginx_example_path`, `nginx_server_name`, `nginx_protocol` |

With `logging.level = "DEBUG"` and `logging.per_step_verbosity = true`, AMP logs each mirror artifact it processes plus the underlying fetch attempts, source URLs, cache hits, and completed downloads. The same logging settings also control command-summary logs for operational workflows such as `verify`, `db cleanup`, `db reset`, `backup create`, `reconcile`, and `maintenance repair`. When `logging.file_path` is configured alongside `stdout` or `stderr`, AMP keeps that high-volume artifact detail in the log file so the console can stay focused on progress output.

`network.parallelism` is the maximum number of Step 3 artifact downloads AMP will run at once for a single mirror sync. The same cap applies across `https`/`http`, `file`, and `rsync`, so higher values improve throughput but also increase upstream connections and local I/O pressure.

`network.retry_count` handles transient transport failures such as timeouts, interrupted reads, and failed `rsync` runs. `network.artifact_integrity_retry_count` handles a different case: when AMP finishes downloading a package artifact but the final file size or SHA256 still does not match the repository metadata. In that case AMP deletes the bad temp file, waits according to `network.backoff_seconds`, and retries the full artifact download from scratch up to the configured extra attempt count before failing the sync.

`backup.retention_count` defaults to `3`, including the backup just created. After a successful
`amp backup create` without `--name`, AMP keeps the newest complete automatic backups by UTC
directory name (`YYYYMMDDTHHMMSSZ`, such as `20261129T071117Z`). It also recognizes complete
backups from older AMP versions with that naming format. Backups with custom names are
never pruned. Set `retention_count = 0` to disable pruning.

## Optional configuration you can add beyond the default

The starter file intentionally omits per-mirror definitions. You add those under `[mirrors.<name>]`.

## Bootstrap and sync behavior

When `amp.toml` is used directly as the config path, AMP treats it as both:

1. the initial seed document for the first DB import, and
2. the default export target for `amp config export` and `amp config sync --to-file`.

Once the DB-backed config document exists, AMP does **not** automatically re-import later TOML edits. Use:

```bash
amp config import --config ./amp.toml
amp config sync --config ./amp.toml --from-file
amp config export --config ./amp.toml
amp config sync --config ./amp.toml --to-file
```

`amp config import` and `amp config sync --from-file` also refresh the generated deployment artifacts for that config (user-systemd units, logrotate config, automation script, and Nginx example), so after an import you should daemon-reload/restart any affected user services and reload Nginx after copying the updated example into place.

Mirror commands and API deployment updates edit the canonical document. They refresh the configured
TOML copy only when it still matches the previous canonical document and uses the same base directory
for relative paths. If AMP reports that it skipped a refresh, compare the TOML and effective config
before importing or exporting; the command's canonical changes were saved. Relative paths in a
document imported with `--file` continue to resolve from the imported file's directory. Invalid
deployment targets are rejected before committing a config import. A filesystem error during artifact
generation is reported separately so you can correct it and refresh without discarding the saved config.

If you prefer a dedicated bootstrap file, create a small TOML file like:

```toml
version = 1

[bootstrap]
database_path = "./var/amp/state/amp.db"
seed_config_path = "./seed.toml"
export_config_path = "./amp.toml"
auto_export = false
```

In that mode, `seed_config_path` is used for the first import when the DB-backed effective config does not exist yet, and `export_config_path` is the default target for exports and DB-to-file sync.

That bootstrap file is **not** only a one-time installer artifact. It is also the most stable runtime entrypoint for long-lived services and automation because it pins:

1. the canonical SQLite database location, and
2. the mutable export file AMP rewrites during config sync or API-driven deployment updates.

Because of that, the generated `amp-api.service` and `amp-automation.sh` default to the bootstrap file rather than the export `amp.toml`.

The generated `amp-api.service` now resolves the current `amp` executable to an absolute path when it writes the unit. That keeps user systemd services working even when `amp` itself lives in a uv-managed tool environment that is not on the user manager PATH.

### `[alerts.email]`

When enabled, AMP sends an SMTP email whenever a CLI command exits with an error **and AMP can load alert settings from the `--config` path**. The alert includes the command line, error type, exit code, and any validation or integrity issues that were part of the failure payload.

| Key | Required | Meaning |
| --- | --- | --- |
| `enabled` | No | Turns email alerts on or off. Defaults to `false`. |
| `host` | Required when `enabled = true` | SMTP hostname. |
| `port` | No | SMTP port. Defaults to `587`. |
| `from_address` | Required when `enabled = true` | Sender address used for the message and, by default, SMTP login. |
| `to_addresses` | Required when `enabled = true` | One or more recipient email addresses. |
| `username` | No | Optional SMTP username. When omitted but `password` is set, AMP logs in with `from_address`. |
| `password` | No | Optional SMTP password. Redacted in `amp config show --format json`. |
| `starttls` | No | Whether AMP should upgrade the SMTP session with STARTTLS. Defaults to `true`. |
| `subject` | No | Subject prefix for alert emails. Defaults to `"AMP error report"`. |

Example:

```toml
[alerts.email]
enabled = true
host = "smtp.example.com"
port = 587
from_address = "amp@example.com"
to_addresses = ["ops@example.com", "repo@example.com"]
username = "amp-alerts"
password = "app-password"
starttls = true
subject = "AMP error report"
```

### `[api]`

These settings define where the AMP API service should bind when enabled.

| Key | Required | Meaning |
| --- | --- | --- |
| `enabled` | No | Whether the installer and deployment asset rewrites should generate the user API service and include the `/api/` reverse-proxy block in the Nginx example. Defaults to `false`. |
| `host` | No | Listener host/interface. Defaults to `127.0.0.1` so AMP can sit behind Nginx or another reverse proxy. |
| `port` | No | Listener port. Defaults to `8081`. |

Example:

```toml
[api]
enabled = true
host = "127.0.0.1"
port = 8081
```

### `[deployment]`

These settings define the generated user-systemd assets, the log rotation service/timer plus config, the automation script/timer, and the local Nginx example file that `amp install` and the deployment API rewrite.

| Key | Required | Meaning |
| --- | --- | --- |
| `user_systemd_dir` | No | Directory where AMP writes user service and timer units. Defaults to `~/.config/systemd/user`. |
| `api_service_name` | No | File name for the generated API user service. Defaults to `amp-api.service`. |
| `automation_service_name` | No | File name for the generated automation oneshot service. Defaults to `amp-automation.service`. |
| `automation_timer_name` | No | File name for the generated automation timer. Defaults to `amp-automation.timer`. |
| `automation_timer_frequency` | No | Frequency or calendar prefix for the automation timer. Use values like `daily`, `Mon..Fri`, or `*-*-01`. Defaults to `daily`. |
| `automation_timer_time` | No | Clock time for the automation timer in `HH:MM` or `HH:MM:SS` format. Defaults to `03:00:00`. |
| `automation_timer_on_calendar` | No | Advanced raw `systemd.timer` `OnCalendar` override. When set, AMP uses this exact value instead of composing one from `automation_timer_frequency` and `automation_timer_time`. |
| `automation_timer_persistent` | No | Whether missed timer runs should catch up when the user service manager returns. Defaults to `true`. |
| `logrotate_service_name` | No | File name for the generated log rotation oneshot service. Defaults to `amp-logrotate.service`. |
| `logrotate_timer_name` | No | File name for the generated log rotation timer. Defaults to `amp-logrotate.timer`. |
| `logrotate_timer_on_calendar` | No | Raw `systemd.timer` `OnCalendar` value for log rotation. Defaults to `daily`. |
| `logrotate_timer_persistent` | No | Whether missed log rotation runs should catch up when the user service manager returns. Defaults to `true`. |
| `logrotate_config_path` | No | Path to the generated logrotate config file. By default AMP keeps it beside the bootstrap/export config files as `./amp-logrotate.conf`. |
| `logrotate_retention_days` | No | Number of daily rotated log archives to keep in the generated logrotate config. Defaults to `14`. |
| `automation_script_path` | No | Path to the generated starter automation script that you can customize for mirror/snapshot/publish workflows. |
| `nginx_example_path` | No | Path to the generated Nginx example file. AMP always writes this example so the published repository can be served even when the API stays disabled. |
| `nginx_server_name` | No | `server_name` value for the generated Nginx example. |
| `nginx_protocol` | No | Which listen directives AMP should render in the Nginx example: `http`, `https`, or `both`. Defaults to `https`. |

Example:

```toml
[deployment]
user_systemd_dir = "~/.config/systemd/user"
api_service_name = "amp-api.service"
automation_service_name = "amp-automation.service"
automation_timer_name = "amp-automation.timer"
automation_timer_frequency = "Mon..Fri"
automation_timer_time = "03:15:00"
automation_timer_persistent = true
logrotate_service_name = "amp-logrotate.service"
logrotate_timer_name = "amp-logrotate.timer"
logrotate_timer_on_calendar = "daily"
logrotate_timer_persistent = true
logrotate_config_path = "./amp-logrotate.conf"
logrotate_retention_days = 14
automation_script_path = "./amp-automation.sh"
nginx_example_path = "./amp-nginx.conf"
nginx_server_name = "repo.example.com"
nginx_protocol = "both"
```

By default, AMP writes `logrotate_config_path` beside your config files and renders a daily rotation policy for `logging.file_path` with `copytruncate`, compression, and `14` retained archives.

Examples:

```toml
# Every day at 03:00 local time
automation_timer_frequency = "daily"
automation_timer_time = "03:00:00"

# Weekdays at 03:15 local time
automation_timer_frequency = "Mon..Fri"
automation_timer_time = "03:15:00"

# Every hour at minute 15 (advanced raw systemd schedule)
automation_timer_on_calendar = "*-*-* *:15:00"

# Serve over plain HTTP only
nginx_protocol = "http"

# Serve over both HTTP and HTTPS
nginx_protocol = "both"
```

### `[mirrors.<name>]`

Each mirror section may define:

| Key | Required | Meaning |
| --- | --- | --- |
| `sources` | Yes | Ordered array of equivalent peer source entries declared with repeated `[[mirrors.<name>.sources]]` tables. Each entry requires its own scalar `url` with the full base URL or local path. |
| `leader_url` | No | Preferred cohort leader URL or path. When set, it must match one configured `sources` entry. AMP tries that peer first for Release verification, then falls back to the remaining peers in declaration order if it fails. |
| `suite` | Yes | Distribution/suite as a string such as `bookworm`, or an array such as `["trixie", "forky"]`. |
| `components` | Yes | Component list, such as `["main"]`. |
| `architectures` | Yes | Binary architectures, such as `["amd64"]`. |
| `security_url` | No | Separate archive URL for security updates. When set, AMP also mirrors `<suite>-security` from this source using the same component, architecture, signature, and transport settings as the primary mirror. This is the simple shortcut form; use `channels` when transports or suites differ per source. |
| `verify_signatures` | No | Whether AMP must verify `InRelease` or `Release`/`Release.gpg`. Defaults to `true` in the model. |
| `trusted_keyring` | Required when `verify_signatures = true` | Imported trusted keyring file used by `gpgv`. |
| `gpgv_binary` | Required when `verify_signatures = true` | Signature verification binary. Defaults to `gpgv`. |
| `include_sources` | No | When `true`, AMP fetches `Sources` indexes and referenced source artifacts in addition to binary packages. |
| `transport` | No | One of `rsync`, `https`, `http`, or `file`. |
| `connect_timeout` | No | Per-mirror connection timeout override. |
| `read_timeout` | No | Per-mirror read inactivity timeout override. |
| `retry_count` | No | Per-mirror retry override. |
| `headers` | No | Additional per-mirror request headers. |

Example rsync-backed Debian mirror:

```toml
[mirrors.debian]
security_url = "rsync://security.example.org/debian-security"
suite = "bookworm"
components = ["main"]
architectures = ["amd64"]
verify_signatures = true
trusted_keyring = "/etc/amp/keyrings/debian-mirror-archive-keyring.gpg"
gpgv_binary = "gpgv"
include_sources = true
transport = "rsync"
connect_timeout = 15
read_timeout = 300
retry_count = 5
leader_url = "rsync://mirror.example.org/debian"

[[mirrors.debian.sources]]
url = "rsync://mirror.example.org/debian"

[[mirrors.debian.sources]]
url = "rsync://backup.example.org/debian"
```

Repeat `[[mirrors.debian.sources]]` to add more peers. Do **not** turn `url` into a TOML list: each source entry keeps one full base URL or path. By default, source order is significant because AMP evaluates peers in the order you declare them. If you want a known-good peer such as `deb.debian.org` to lead without reordering the rest of the list, set `leader_url` to that exact source URL or path. The preferred leader is tried first, and later peers join the cohort only when their verified Release content matches exactly.

`read_timeout` is an idle-read timeout, not a cap on total mirror runtime. Large archives such as Debian backports often need a few minutes here so AMP can retry stalled reads and fall back to secondary sources instead of aborting early. When an `http`, `https`, or `rsync` artifact download stalls mid-transfer, AMP keeps the partial temp file and retries from that offset when the upstream supports range or partial continuation, so multi-gigabyte packages do not always restart from zero.

With the example above, AMP mirrors:

1. `bookworm` from `rsync://mirror.example.org/debian`
2. `bookworm-security` from `rsync://security.example.org/debian-security`

Security updates are merged into the same AMP mirror state, so snapshots and publications created from that mirror include both the primary archive content and the matching security archive content.

For more control, AMP also supports **channelized mirrors** so sources such as `main`, `updates`, `security`, and `backports` stay isolated and can each use different transports:

```toml
[mirrors.debian]
components = ["main", "contrib", "non-free", "non-free-firmware"]
architectures = ["amd64"]
verify_signatures = true
trusted_keyring = "/etc/amp/keyrings/debian-mirror-archive-keyring.gpg"

[[mirrors.debian.channels]]
name = "main"
suite = "bookworm"
transport = "rsync"

[[mirrors.debian.channels.sources]]
url = "rsync://mirror.example.org/debian"

[[mirrors.debian.channels.sources]]
url = "rsync://mirror-2.example.org/debian"

[[mirrors.debian.channels.sources]]
url = "rsync://mirror-3.example.org/archives/debian"

[[mirrors.debian.channels]]
name = "updates"
suite = "bookworm-updates"
transport = "rsync"

[[mirrors.debian.channels.sources]]
url = "rsync://mirror.example.org/debian"

[[mirrors.debian.channels]]
name = "security"
suite = "bookworm-security"
transport = "https"

[[mirrors.debian.channels.sources]]
url = "https://security.debian.org/debian-security"

[[mirrors.debian.channels]]
name = "backports"
suite = "bookworm-backports"
transport = "https"

[[mirrors.debian.channels.sources]]
url = "https://deb.debian.org/debian"
```

Each channel inherits the parent mirror settings and may override source-specific values such as `sources`, `leader_url`, `suite`, `transport`, `connect_timeout`, `read_timeout`, `retry_count`, and `headers`.

To attach multiple peers to one channel, repeat `[[mirrors.<name>.channels.sources]]` immediately after that channel block. Keep `url` as a single string per source entry, not a list, and keep all source entries for that channel together before the next `[[mirrors.<name>.channels]]` block. Order matters here too unless you set that channel's own `leader_url`: AMP evaluates channel peers in source order by default, the preferred `leader_url` peer is tried first when configured, and later peers are admitted only if their verified Release content matches exactly. When a parent mirror sets `leader_url`, channels inherit it automatically as long as that URL or path is still one of the channel's configured sources after normalizing harmless trailing-slash differences; channels whose source list no longer includes it fall back to `null` unless they set their own `leader_url`.

That configuration expands into concrete mirrors such as:

1. `debian-main`
2. `debian-updates`
3. `debian-security`
4. `debian-backports`

This is the recommended configuration when:

1. not every source channel exists on the same upstream mirror
2. different channels need different transports such as `rsync` and `https`
3. you want to keep channel provenance isolated instead of merging everything into one mirror immediately

To publish those channels in a Debian-style layout under one top-level root, snapshot each concrete mirror independently and then publish them together:

```bash
amp mirror sync debian-main --config ./amp.toml
amp mirror sync debian-updates --config ./amp.toml
amp mirror sync debian-security --config ./amp.toml
amp mirror sync debian-backports --config ./amp.toml

amp snapshot create bookworm-main-20260607 --from-mirror debian-main --config ./amp.toml
amp snapshot create bookworm-updates-20260607 --from-mirror debian-updates --config ./amp.toml
amp snapshot create bookworm-security-20260607 --from-mirror debian-security --config ./amp.toml
amp snapshot create bookworm-backports-20260607 --from-mirror debian-backports --config ./amp.toml

amp publish apply debian \
  --snapshot bookworm-main-20260607 \
  --snapshot bookworm-updates-20260607 \
  --snapshot bookworm-security-20260607 \
  --snapshot bookworm-backports-20260607 \
  --config ./amp.toml
```

That produces one publication root like:

```text
debian/
  dists/
    bookworm/
    bookworm-updates/
    bookworm-security/
    bookworm-backports/
  pool/
```

For the common case where every channel snapshot should share the same suffix, AMP also supports a shorthand:

```bash
amp snapshot create 20260607 --from-mirror debian --config ./amp.toml
amp publish apply debian --from-mirror debian --snapshot-suffix 20260607 --config ./amp.toml --progress
```

That automatically expands to snapshot names such as:

1. `debian-main-20260607`
2. `debian-updates-20260607`
3. `debian-security-20260607`
4. `debian-backports-20260607`

The same selectors and suffix shorthand work when dropping snapshots later. For example, `amp snapshot drop debian` drops every snapshot sourced from that parent mirror, `amp snapshot drop security` drops snapshots sourced from the matching channel mirror, and `amp snapshot drop 20260607 --from-mirror debian` resolves the same per-channel snapshot names created by the shorthand workflow.

When you inspect channelized mirrors with `amp mirror list --format text`, AMP groups the concrete mirrors beneath their parent entry so the human-readable output mirrors the original config structure.

When `suite` is an array, AMP expands that one config entry into concrete mirror names for runtime and CLI use. For example:

```toml
[mirrors.debian]
suite = ["trixie", "forky"]
components = ["main"]
architectures = ["amd64"]
verify_signatures = false
transport = "rsync"

[[mirrors.debian.sources]]
url = "rsync://mirror.example.org/debian"
```

That yields these concrete mirror names:

1. `debian-trixie`
2. `debian-forky`

Those are the names you use with commands such as:

```bash
amp mirror show debian-trixie --config ./amp.toml
amp mirror update debian-forky --config ./amp.toml
amp mirror drop debian-trixie --config ./amp.toml
```

Example local filesystem mirror for testing:

```toml
[mirrors.local]
suite = "bookworm"
components = ["main"]
architectures = ["amd64"]
verify_signatures = false
include_sources = true
transport = "file"

[[mirrors.local.sources]]
url = "/srv/mirrors/debian"
```

## Notes on trusted keyrings

The `trusted_keyring` value is **not** a magic system default. It should point at a keyring file you intentionally created or imported.

That matches the operator flow shown in Aptly's mirror tutorial, where Aptly warns:

> Looks like your keyring with trusted keys is empty. You might consider importing some keys.

AMP follows the same explicit trust model: if you want signature verification, import the archive keys you trust and point the mirror at that keyring.

## Notes on rsync mirrors

AMP now supports `rsync` as a first-class mirror transport. For remote mirrors, use one of:

1. `rsync://mirror.example.org/debian`
2. `mirror.example.org::debian`
3. `mirror.example.org:/srv/mirror/debian`

Local filesystem paths are also accepted with `transport = "rsync"` so workflow tests and local staging can exercise the same transport path.

When multiple `sources` are set, list them in the order you want AMP to evaluate them unless you also set `leader_url` to pin a specific preferred peer. AMP tries the preferred leader first when configured; otherwise the first peer whose signed Release metadata verifies successfully becomes the cohort leader candidate for that suite. Only peers whose verified Release content matches exactly are admitted to the cohort, and artifact downloads plus retries stay within that admitted peer set. This is most useful when one mirror lags on a single file while another already has the same signed metadata and content in place.

## Notes on logging destinations

`logging.destination` still controls the primary sink:

1. `stderr`
2. `stdout`
3. `file`

When `logging.file_path` is set and the destination is `stderr` or `stdout`, AMP now mirrors those log lines to the file as well. When the destination is `file`, AMP writes only to the file.

## Notes on publication signing

When publication signing is enabled, AMP signs the generated `Release` file during `publish apply` **after** AMP has written the staged `Packages`, `Sources`, and `Release` files and **before** the staged tree is atomically promoted into the live publication path. The signing step emits:

1. `InRelease`
2. `Release.gpg`

Signing config lives under `[signing]` and applies to publication workflows:

```toml
[signing]
enabled = true
key_id = "FULL_FINGERPRINT_OR_LONG_KEY_ID"
gpg_binary = "gpg"
home_dir = "/home/amp/.gnupg"
```

Use a full fingerprint or at least a long key ID rather than the last 8 characters. Short key IDs are easier to collide and can select the wrong key when multiple keys are present in the keyring.

## How to review the effective configuration

Use:

```bash
amp config show --config ./amp.toml --format json
```

That shows the normalized configuration with sensitive-looking fields redacted in the output.
