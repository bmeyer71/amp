# AMP CLI usage guide

This guide is the command-oriented reference for the current AMP CLI. It includes:

1. common CLI conventions,
2. end-to-end usage scenarios,
3. the available commands and options as they exist today.

For installation and environment setup, see [`installation.md`](./installation.md). For configuration structure and TOML keys, see [`configuration.md`](./configuration.md). For the HTTP endpoint catalog and the built-in API docs URLs, see [`api.md`](./api.md).

## Common CLI conventions

1. Most commands accept `--config ./amp.toml` to point at the AMP bootstrap/seed config path.
2. Most commands support `--format text` or `--format json`. Use `json` for automation and `text` for operator-facing output.
3. Long-running commands that support `--progress` write progress to **stderr** so the normal command payload can still be consumed from **stdout**.
4. Destructive workflows such as `amp mirror purge` and `amp db reset` are preview-first. Review the preview, then re-run with `--execute`.
5. Channelized mirror definitions expand one logical config entry into concrete mirror names such as `debian-main` and `debian-security`.
6. After first import, AMP treats the DB-backed effective config as canonical. Manual TOML edits are ignored until you run `amp config import` or `amp config sync --from-file`.

## Usage scenarios

### 1. Bootstrap a new AMP workspace manually with `amp init`

```bash
amp init --config ./amp.toml
amp config validate --config ./amp.toml
amp config show --config ./amp.toml --format json
```

Use this when you want the smallest/manual starting point: a starter config, runtime directories, and a fresh baseline database, without generated deployment assets.

### 1a. Re-import or export the canonical config

```bash
amp config import --config ./amp.toml
amp config export --config ./amp.toml
amp config sync --config ./amp.toml --to-file
```

Use this when you edit the seed/export TOML intentionally and need to refresh the DB-backed effective config, or when you want to rewrite the TOML file from the canonical DB state. Importing from file now also refreshes the generated deployment artifacts (user-systemd units, logrotate config, automation script, and Nginx example), so plan to daemon-reload/restart any affected user services and reload Nginx after copying the updated example into place.

### 1b. Generate bootstrap and deployment assets with `amp install`

```bash
amp install \
  --automation-timer-frequency daily \
  --automation-timer-time 03:00:00 \
  --nginx-protocol https \
  --non-interactive \
  --format json
```

Use this when you want AMP to handle the same core bootstrap/import work for you **and** generate deployment scaffolding in one workflow: a bootstrap config, a full seed/export config, a user-scoped automation service/timer, a user-scoped log rotation service/timer plus config, a starter automation script, and an Nginx example for the published repository. Add `--enable-api` when you also want the user-scoped API service and the `/api/` proxy block. In interactive mode, AMP asks for the config path and AMP data root path before it asks for the bootstrap/export file names.

The generated service/script assets intentionally use the bootstrap config path because it is the stable pointer to the canonical DB-backed config and the mutable export file AMP keeps in sync. The generated automation script also seeds overridable config/data/logging path variables from the install paths you chose, and the generated seed config keeps `logging.file_path` aligned with that data root. The generated API service resolves the current `amp` executable to an absolute path, so user systemd does not need an `amp` shim on PATH. The generated log rotation assets target that same `logging.file_path`, keep `14` daily archives by default, and write `amp-logrotate.conf` beside the config files unless you change `[deployment].logrotate_config_path`.

The generated Nginx example exposes `/debian/` for the repository and `/keys/` for exported signing keys by default; rename `/debian` if your publication uses a different root. HTTPS examples now render `listen 443 ssl;` with a separate `http2 on;` directive.

Common schedule examples:

```bash
# Every day at 03:00
amp install --automation-timer-frequency daily --automation-timer-time 03:00:00

# Weekdays at 03:15
amp install --automation-timer-frequency 'Mon..Fri' --automation-timer-time 03:15:00

# Every hour at minute 15 with a raw systemd override
amp install --automation-timer-on-calendar '*-*-* *:15:00'

# HTTP only, HTTPS only, or both in the generated Nginx example
amp install --nginx-protocol http
amp install --nginx-protocol https
amp install --nginx-protocol both
```

You usually choose either **1** or **1b** as your starting path:

1. `amp init` for a manual/minimal workflow
2. `amp install` for a scaffolded/deployment-oriented workflow

If you already used `amp install`, you typically do not need to run `amp init` first.

### 1c. Preview or remove an AMP workspace with `amp uninstall`

```bash
amp uninstall --config /srv/amp/amp.bootstrap.toml --format json
amp uninstall --config /srv/amp/amp.bootstrap.toml --execute --format json
```

Use the first command to review the destructive uninstall plan. Re-run with `--execute` to confirm removal. During execution, AMP pre-cleans the published output tree before removing the larger runtime directory set. `--path /srv/amp` is a shorthand when you kept the default installer filenames there; use `--config` when you installed with custom config file names or are uninstalling a manual `amp init` workspace.

### 2. Create and sync a mirror

```bash
amp mirror create debian \
  --source-url rsync://mirror.example.org/debian \
  --suite bookworm \
  --component main \
  --architecture amd64 \
  --transport rsync \
  --config ./amp.toml

amp mirror sync debian --config ./amp.toml --progress
amp mirror list --config ./amp.toml --format json
```

Use this for a single-source mirror or as the base for later snapshots.

For scheduled automation, `amp mirror update` is currently an equivalent alias of `amp mirror sync`; the generated installer script uses `update` because the wording is clearer for recurring runs.

### 3. Publish a snapshot and later switch it in place

```bash
amp snapshot create bookworm-20260609 --from-mirror debian --config ./amp.toml
amp publish apply stable bookworm-20260609 --config ./amp.toml --progress

amp snapshot create bookworm-20260610 --from-mirror debian --config ./amp.toml
amp publish switch stable bookworm-20260610 --config ./amp.toml --progress
```

Use `publish apply` to create or replace a publication and `publish switch` when you want the intent to be explicit: keep the publication name/path, but replace the attached snapshots.

To inspect rollbackable publication history or prune an old inactive revision after a switch:

```bash
amp publish revisions stable --config ./amp.toml
amp publish cleanup stable --revision 1 --config ./amp.toml
```

### 4. Publish channelized mirrors under one root

```bash
amp mirror sync debian --config ./amp.toml
amp snapshot create 20260609 --from-mirror debian --config ./amp.toml
amp publish apply debian \
  --from-mirror debian \
  --snapshot-suffix 20260609 \
  --config ./amp.toml \
  --progress
```

This is the shorthand flow for parent/channel mirror layouts such as `main` + `security`.

The same shorthand works when you want to drop the generated snapshots later:

```bash
amp snapshot drop 20260609 --from-mirror debian --config ./amp.toml
```

### 5. Preview and execute a mirror purge

```bash
amp mirror purge security --config ./amp.toml --format json

amp mirror purge security \
  --execute \
  --switch-publications \
  --config ./amp.toml \
  --format json
```

Use the preview to see which snapshots and publications would be affected before you allow AMP to switch or drop dependent publication state.

### 6. Reset the database and rebuild metadata from disk

```bash
amp db reset --config ./amp.toml --format json
amp db reset --config ./amp.toml --format json --execute --progress
```

Use this when development schema changes make a fresh database simpler than carrying forward old dev-only metadata. The reset keeps valid content-addressed pool blobs on disk, reindexes them, and resyncs configured mirrors unless you pass `--skip-mirror-sync`.

### 7. Repair and verify runtime state

```bash
amp reconcile --config ./amp.toml --format json
amp maintenance repair --all --config ./amp.toml --format json
amp verify --config ./amp.toml --format json --progress
```

Use this flow after unexpected interruptions, manual filesystem changes, or after moving runtime state between paths.

### 8. Inspect snapshots and publications for one mirror

```bash
amp snapshot list --for-mirror debian --config ./amp.toml --format json
amp snapshot list --for-mirror security --config ./amp.toml --format json

amp publish list --for-mirror debian --config ./amp.toml --format json
amp publish list --for-mirror security --config ./amp.toml --format json
```

Use this when you want to answer questions like:

1. which snapshots were created from a specific mirror or channel,
2. which active publications currently depend on that mirror,
3. whether a mirror cleanup would affect live publication state.

## Mirror list output notes

`amp mirror list` behaves slightly differently depending on the output format:

1. `--format text` emits one-line summaries by default so large lists stay easy to scan.
2. Adding `--details` restores the full structured text output; for channelized mirrors that detailed view still groups channels beneath the parent entry.
3. `--format json` returns a flat `mirrors` list, but each mirror entry includes `parent_name` and `channel_name` so channel relationships remain explicit.

`amp repo list`, `amp snapshot list`, and `amp publish list` follow the same pattern: concise text summaries by default, `--details` for full text entries, and unchanged full JSON payloads.

## Command tree

```text
usage: amp [-h] {init,install,uninstall,config,mirror,repo,snapshot,publish,api,serve,backup,reconcile,maintenance,verify,db} ...

AMP APT repository manager

positional arguments:
  {init,install,uninstall,config,mirror,repo,snapshot,publish,api,serve,backup,reconcile,maintenance,verify,db}
    init                write a starter configuration and bootstrap local runtime state
    install             generate bootstrap/config artifacts and user deployment files
    uninstall          preview or remove AMP runtime state and generated deployment files
    config              configuration workflows
    mirror              mirror workflows
    repo                local repository workflows
    snapshot            snapshot workflows
    publish             filesystem publication workflows
    api                 FastAPI service workflows
    serve               serve the published repository with a Python test server
    backup              backup and restore workflows
    reconcile           report filesystem-vs-database differences
    maintenance         repair and cleanup workflows
    verify              run read-only integrity checks
    db                  database maintenance workflows
```

## Command reference

### `amp init`

```text
usage: amp init [-h] [--config CONFIG] [--force] [--format {text,json}]

options:
  -h, --help            show this help message and exit
  --config CONFIG       path to the AMP TOML config
  --force               overwrite an existing config file
  --format {text,json}  result output format
```

### `amp install`

```text
usage: amp install [-h] [--path PATH]
                   [--bootstrap-config BOOTSTRAP_CONFIG]
                   [--export-config EXPORT_CONFIG] [--data-root DATA_ROOT]
                   [--enable-api] [--api-host API_HOST] [--api-port API_PORT]
                   [--user-systemd-dir USER_SYSTEMD_DIR]
                   [--automation-script-path AUTOMATION_SCRIPT_PATH]
                   [--automation-timer-frequency AUTOMATION_TIMER_FREQUENCY]
                   [--automation-timer-time AUTOMATION_TIMER_TIME]
                   [--automation-timer-on-calendar AUTOMATION_TIMER_ON_CALENDAR]
                   [--nginx-config-path NGINX_CONFIG_PATH]
                   [--nginx-server-name NGINX_SERVER_NAME]
                   [--nginx-protocol {http,https,both}] [--non-interactive]
                   [--format {text,json}]

options:
  -h, --help            show this help message and exit
  --path PATH           base path for generated config files and default local
                        artifacts
  --bootstrap-config BOOTSTRAP_CONFIG
                        bootstrap config filename or path (relative values
                        resolve from --path)
  --export-config EXPORT_CONFIG
                        seed/export config filename or path (relative values
                        resolve from --path)
  --data-root DATA_ROOT
                        AMP data root path for the generated config (relative
                        values resolve from --path)
  --enable-api          enable API defaults in the generated config
  --api-host API_HOST   API bind host for generated config and service assets
  --api-port API_PORT   API bind port for generated config and service assets
  --user-systemd-dir USER_SYSTEMD_DIR
                        user systemd directory for generated service and timer
                        units
  --automation-script-path AUTOMATION_SCRIPT_PATH
                        path for the generated automation script (relative
                        values resolve from --path)
  --automation-timer-frequency AUTOMATION_TIMER_FREQUENCY
                        frequency or calendar prefix for the generated
                        automation timer
  --automation-timer-time AUTOMATION_TIMER_TIME
                        time of day for the generated automation timer
                        (HH:MM or HH:MM:SS)
  --automation-timer-on-calendar AUTOMATION_TIMER_ON_CALENDAR
                        advanced raw OnCalendar override for the generated
                        automation timer
  --nginx-config-path NGINX_CONFIG_PATH
                        target path for the generated Nginx config (relative
                        values resolve from --path)
  --nginx-server-name NGINX_SERVER_NAME
                        server_name for the generated Nginx config
  --nginx-protocol {http,https,both}
                        listen mode for the generated Nginx example
  --non-interactive     accept defaults for any unspecified installer prompts
  --format {text,json}  result output format
```

### `amp uninstall`

```text
usage: amp uninstall [-h] [--path PATH] [--config CONFIG] [--execute]
                     [--format {text,json}]

options:
  -h, --help            show this help message and exit
  --path PATH           base path used to locate the default AMP
                        bootstrap/export config files
  --config CONFIG       path to the AMP bootstrap or export config (relative
                        values resolve from --path when set)
  --execute             apply the uninstall plan after reviewing the destructive preview
  --format {text,json}  result output format
```

### `amp config validate`

```text
usage: amp config validate [-h] [--config CONFIG] [--format {text,json}]

options:
  -h, --help            show this help message and exit
  --config CONFIG       path to the AMP TOML config
  --format {text,json}  result output format
```

### `amp config show`

```text
usage: amp config show [-h] [--config CONFIG] [--format {text,json}]

options:
  -h, --help            show this help message and exit
  --config CONFIG       path to the AMP TOML config
  --format {text,json}  result output format
```

### `amp config import`

```text
usage: amp config import [-h] [--config CONFIG] [--file FILE_PATH] [--format {text,json}]

options:
  -h, --help            show this help message and exit
  --config CONFIG       path to the AMP bootstrap or seed config
  --file FILE_PATH      source config file to import (defaults to the bootstrap-config seed/export path)
  --format {text,json}  result output format
```

`amp config import` also rewrites the generated deployment artifacts for the imported config and reports the follow-up notices needed for systemd and Nginx.

### `amp config export`

```text
usage: amp config export [-h] [--config CONFIG] [--file FILE_PATH] [--format {text,json}]

options:
  -h, --help            show this help message and exit
  --config CONFIG       path to the AMP bootstrap config
  --file FILE_PATH      target TOML file to export to (defaults to the bootstrap-config export path)
  --format {text,json}  result output format
```

### `amp config sync`

```text
usage: amp config sync [-h] [--config CONFIG] [--file FILE_PATH] [--from-file | --to-file] [--format {text,json}]

options:
  -h, --help            show this help message and exit
  --config CONFIG       path to the AMP bootstrap config
  --file FILE_PATH      optional source/target TOML file for the sync operation
  --from-file           import from a TOML file into the canonical DB-backed config store
  --to-file             export the canonical DB-backed config store to a TOML file (default)
  --format {text,json}  result output format
```

When you use `amp config sync --from-file`, AMP performs the same deployment-artifact refresh as `amp config import`.

### `amp mirror create`

```text
usage: amp mirror create [-h] --suite SUITES --component COMPONENTS --architecture ARCHITECTURES
                         --source-url SOURCE_URLS [--leader-url LEADER_URL]
                         [--security-url SECURITY_URL] [--transport TRANSPORT]
                         [--ignore-signatures] [--keyring TRUSTED_KEYRING] [--gpgv-binary GPGV_BINARY]
                         [--with-sources] [--connect-timeout CONNECT_TIMEOUT] [--read-timeout READ_TIMEOUT]
                         [--retry-count RETRY_COUNT] [--header HEADERS] [--config CONFIG] [--format {text,json}]
                         name

positional arguments:
  name                  base mirror name

options:
  -h, --help            show this help message and exit
  --source-url SOURCE_URLS
                        mirror source URL or local path (repeatable)
  --leader-url LEADER_URL
                        preferred cohort leader URL or path; must match one configured source
  --suite SUITES        mirror suite/distribution (repeatable)
  --component COMPONENTS
                        mirror component (repeatable)
  --architecture ARCHITECTURES
                        mirror architecture (repeatable)
  --security-url SECURITY_URL
                        optional security archive URL; AMP mirrors `<suite>-security` from this source
  --transport TRANSPORT
                        mirror transport override
  --ignore-signatures   disable Release signature verification
  --keyring, --trusted-keyring TRUSTED_KEYRING
                        trusted keyring for Release verification
  --gpgv-binary GPGV_BINARY
                        signature verification binary
  --with-sources        download source packages in addition to binary packages
  --connect-timeout CONNECT_TIMEOUT
                        per-mirror connection timeout override
  --read-timeout READ_TIMEOUT
                        per-mirror read timeout override
  --retry-count RETRY_COUNT
                        per-mirror retry override
  --header HEADERS      request header override as KEY=VALUE (repeatable)
  --config CONFIG       path to the AMP TOML config
  --format {text,json}  result output format
```

### `amp mirror edit`

```text
usage: amp mirror edit [-h] [--source-url SOURCE_URLS] [--clear-sources] [--leader-url LEADER_URL]
                       [--clear-leader-url] [--component COMPONENTS] [--architecture ARCHITECTURES]
                       [--security-url SECURITY_URL]
                       [--clear-security-url] [--transport TRANSPORT] [--ignore-signatures] [--verify-signatures]
                       [--keyring TRUSTED_KEYRING] [--clear-keyring] [--gpgv-binary GPGV_BINARY] [--with-sources]
                       [--without-sources] [--connect-timeout CONNECT_TIMEOUT] [--clear-connect-timeout]
                       [--read-timeout READ_TIMEOUT] [--clear-read-timeout] [--retry-count RETRY_COUNT]
                       [--clear-retry-count] [--header HEADERS] [--clear-headers] [--config CONFIG]
                       [--format {text,json}]
                       name

positional arguments:
  name                  mirror name

options:
  -h, --help            show this help message and exit
  --source-url SOURCE_URLS
                        replace mirror source URLs or paths (repeatable)
  --clear-sources       remove all configured mirror sources
  --leader-url LEADER_URL
                        set or replace the preferred cohort leader URL or path
  --clear-leader-url    remove the configured preferred cohort leader URL or path
  --component COMPONENTS
                        replace mirror components (repeatable)
  --architecture ARCHITECTURES
                        replace mirror architectures (repeatable)
  --security-url SECURITY_URL
                        set or replace the security archive URL
  --clear-security-url  remove the configured security archive URL
  --transport TRANSPORT
                        updated mirror transport
  --ignore-signatures   disable Release signature verification
  --verify-signatures   enable Release signature verification
  --keyring, --trusted-keyring TRUSTED_KEYRING
                        updated trusted keyring for Release verification
  --clear-keyring       remove the configured trusted keyring
  --gpgv-binary GPGV_BINARY
                        updated signature verification binary
  --with-sources        download source packages in addition to binary packages
  --without-sources     stop downloading source packages
  --connect-timeout CONNECT_TIMEOUT
                        updated per-mirror connection timeout override
  --clear-connect-timeout
                        remove the per-mirror connection timeout override
  --read-timeout READ_TIMEOUT
                        updated per-mirror read timeout override
  --clear-read-timeout  remove the per-mirror read timeout override
  --retry-count RETRY_COUNT
                        updated per-mirror retry override
  --clear-retry-count   remove the per-mirror retry override
  --header HEADERS      replace request headers with KEY=VALUE entries
  --clear-headers       remove all configured per-mirror request headers
  --config CONFIG       path to the AMP TOML config
  --format {text,json}  result output format
```

### `amp mirror list`

```text
usage: amp mirror list [-h] [--config CONFIG] [--format {text,json}] [--details]

options:
  -h, --help            show this help message and exit
  --config CONFIG       path to the AMP TOML config
  --format {text,json}  result output format
  --details             show full details for each mirror in text output
```

### `amp mirror show`

```text
usage: amp mirror show [-h] [--config CONFIG] [--format {text,json}] name

positional arguments:
  name                  mirror name

options:
  -h, --help            show this help message and exit
  --config CONFIG       path to the AMP TOML config
  --format {text,json}  result output format
```

### `amp mirror sync`

```text
usage: amp mirror sync [-h] [--config CONFIG] [--format {text,json}] [--progress] name

positional arguments:
  name                  mirror name

options:
  -h, --help            show this help message and exit
  --config CONFIG       path to the AMP TOML config
  --format {text,json}  result output format
  --progress            display stage-based progress bars on stderr while syncing
```

Mirror sync commits its catalog and provenance together after download and verification. A failed
commit leaves the prior catalog in place. Verified files from a failed attempt can remain in the
content-addressed pool without database references; use `amp db cleanup --scan-orphans` to inspect
them, and only execute orphan removal while syncs and other pool writers are paused.

### `amp mirror update`

```text
usage: amp mirror update [-h] [--config CONFIG] [--format {text,json}] [--progress] name

positional arguments:
  name                  mirror name

options:
  -h, --help            show this help message and exit
  --config CONFIG       path to the AMP TOML config
  --format {text,json}  result output format
  --progress            display stage-based progress bars on stderr while syncing
```

### `amp mirror drop`

```text
usage: amp mirror drop [-h] [--force] [--config CONFIG] [--format {text,json}] name

positional arguments:
  name                  mirror name

options:
  -h, --help            show this help message and exit
  --force               drop mirror metadata even if snapshots were created from it
  --config CONFIG       path to the AMP TOML config
  --format {text,json}  result output format
```

### `amp mirror purge`

```text
usage: amp mirror purge [-h] [--execute] [--switch-publications] [--drop-publications] [--config CONFIG]
                        [--format {text,json}]
                        selectors [selectors ...]

positional arguments:
  selectors             mirror selector (concrete mirror name, channel name, or parent mirror name)

options:
  -h, --help            show this help message and exit
  --execute             apply the purge plan instead of only previewing it
  --switch-publications
                        switch dependent publications to their remaining snapshots during execution
  --drop-publications   drop dependent publications that would become empty during execution
  --config CONFIG       path to the AMP TOML config
  --format {text,json}  result output format
```

### `amp mirror sync-status`

```text
usage: amp mirror sync-status [-h] [--live] [--verbose] [--watch] [--interval INTERVAL] [--config CONFIG]
                            [--format {text,json}] [name]

positional arguments:
  name                  optional mirror name

options:
  -h, --help            show this help message and exit
  --live                include dispatcher queue, worker, and peer activity snapshots when available
  --verbose             expand live peer and active-download details onto separate lines
  --watch               refresh live sync status until interrupted or the dispatcher finishes
  --interval INTERVAL   watch refresh interval in seconds (default: 1.0)
  --config CONFIG       path to the AMP TOML config
  --format {text,json}  result output format
```

Run `amp mirror sync-status <name> --live` from another terminal during a sync to inspect the dispatcher snapshot under `temp_path`, including queued/completed artifact counts, worker utilization, per-peer in-flight bytes, and currently active artifact paths. `--format text` now renders a compact 1-2 line live summary, `--verbose` expands peer/download entries onto separate lines, and `amp mirror sync-status <name> --live --watch` refreshes that summary in real time until the dispatcher finishes or you interrupt it. When no runtime snapshot is present, `dispatcher_status` is `null`.

### `amp repo create`

```text
usage: amp repo create [-h] --suite SUITE --component COMPONENTS --architecture ARCHITECTURES
                       [--description DESCRIPTION] [--config CONFIG] [--format {text,json}]
                       name

positional arguments:
  name                  repository name

options:
  -h, --help            show this help message and exit
  --suite SUITE         repository suite/distribution
  --component COMPONENTS
                        repository component (repeatable)
  --architecture ARCHITECTURES
                        repository architecture (repeatable)
  --description DESCRIPTION
                        optional repository description
  --config CONFIG       path to the AMP TOML config
  --format {text,json}  result output format
```

### `amp repo list`

```text
usage: amp repo list [-h] [--config CONFIG] [--format {text,json}] [--details]

options:
  -h, --help            show this help message and exit
  --config CONFIG       path to the AMP TOML config
  --format {text,json}  result output format
  --details             show full details for each repository in text output
```

### `amp repo show`

```text
usage: amp repo show [-h] [--config CONFIG] [--format {text,json}] name

positional arguments:
  name                  repository name

options:
  -h, --help            show this help message and exit
  --config CONFIG       path to the AMP TOML config
  --format {text,json}  result output format
```

### `amp repo remove`

```text
usage: amp repo remove [-h] [--config CONFIG] [--format {text,json}] name

positional arguments:
  name                  repository name

options:
  -h, --help            show this help message and exit
  --config CONFIG       path to the AMP TOML config
  --format {text,json}  result output format
```

### `amp repo import-mirror`

```text
usage: amp repo import-mirror [-h] --from-mirror FROM_MIRROR [--config CONFIG] [--format {text,json}] name

positional arguments:
  name                  repository name

options:
  -h, --help            show this help message and exit
  --from-mirror FROM_MIRROR
                        source mirror name
  --config CONFIG       path to the AMP TOML config
  --format {text,json}  result output format
```

### `amp repo add-file`

```text
usage: amp repo add-file [-h] [--component COMPONENT] [--config CONFIG] [--format {text,json}] name file

positional arguments:
  name                  repository name
  file                  path to the .deb file

options:
  -h, --help            show this help message and exit
  --component COMPONENT
                        repository component override
  --config CONFIG       path to the AMP TOML config
  --format {text,json}  result output format
```

### `amp repo remove-package`

```text
usage: amp repo remove-package [-h] [--version VERSION] [--architecture ARCHITECTURE] [--config CONFIG]
                               [--format {text,json}]
                               name package_name

positional arguments:
  name                  repository name
  package_name          package name

options:
  -h, --help            show this help message and exit
  --version VERSION     optional package version filter
  --architecture ARCHITECTURE
                        optional package architecture filter
  --config CONFIG       path to the AMP TOML config
  --format {text,json}  result output format
```

### `amp snapshot create`

```text
usage: amp snapshot create [-h] [--from-mirror FROM_MIRROR] [--from-repository FROM_REPOSITORY]
                           [--description DESCRIPTION] [--config CONFIG] [--format {text,json}]
                           name

positional arguments:
  name                  snapshot name

options:
  -h, --help            show this help message and exit
  --from-mirror FROM_MIRROR
                        source mirror name
  --from-repository FROM_REPOSITORY
                        source repository name
  --description DESCRIPTION
                        optional snapshot description
  --config CONFIG       path to the AMP TOML config
  --format {text,json}  result output format
```

### `amp snapshot list`

```text
usage: amp snapshot list [-h] [--for-mirror FOR_MIRROR] [--config CONFIG] [--format {text,json}]
                        [--details]

options:
  -h, --help            show this help message and exit
  --for-mirror FOR_MIRROR
                        filter snapshots to a mirror selector (concrete mirror name, channel name, or parent mirror
                        name)
  --config CONFIG       path to the AMP TOML config
  --format {text,json}  result output format
  --details             show full details for each snapshot in text output
```

### `amp snapshot show`

```text
usage: amp snapshot show [-h] [--config CONFIG] [--format {text,json}] name

positional arguments:
  name                  snapshot name

options:
  -h, --help            show this help message and exit
  --config CONFIG       path to the AMP TOML config
  --format {text,json}  result output format
```

### `amp snapshot diff`

```text
usage: amp snapshot diff [-h] [--config CONFIG] [--format {text,json}] left right

positional arguments:
  left                  left snapshot
  right                 right snapshot

options:
  -h, --help            show this help message and exit
  --config CONFIG       path to the AMP TOML config
  --format {text,json}  result output format
```

### `amp snapshot drop`

```text
usage: amp snapshot drop [-h] [--from-mirror FROM_MIRROR] [--config CONFIG] [--format {text,json}]
                         selectors [selectors ...]

positional arguments:
  selectors             snapshot name or source mirror selector (concrete mirror name, channel name, or parent mirror
                        name)

options:
  -h, --help            show this help message and exit
  --from-mirror FROM_MIRROR
                        mirror or mirror-group selector to derive snapshot names from the provided suffixes
  --config CONFIG       path to the AMP TOML config
  --format {text,json}  result output format
```

### `amp publish apply`

```text
usage: amp publish apply [-h] name [snapshot] [--snapshot SNAPSHOTS] [--from-mirror FROM_MIRROR] [--snapshot-suffix SNAPSHOT_SUFFIX] [--progress] [--config CONFIG] [--format {text,json}]

positional arguments:
  name                  publication name
  snapshot              snapshot name

options:
  -h, --help            show this help message and exit
  --snapshot SNAPSHOTS  snapshot name to include in the publication (repeatable)
  --from-mirror FROM_MIRROR
                        mirror or mirror-group selector to derive snapshot names from
  --snapshot-suffix SNAPSHOT_SUFFIX
                        suffix to append to each selected mirror name when deriving snapshot names
  --progress            display publish progress on stderr while building the publication
  --config CONFIG       path to the AMP TOML config
  --format {text,json}  result output format
```

### `amp publish switch`

```text
usage: amp publish switch [-h] name [snapshot] [--snapshot SNAPSHOTS] [--from-mirror FROM_MIRROR] [--snapshot-suffix SNAPSHOT_SUFFIX] [--progress] [--config CONFIG] [--format {text,json}]

positional arguments:
  name                  publication name
  snapshot              snapshot name

options:
  -h, --help            show this help message and exit
  --snapshot SNAPSHOTS  snapshot name to include in the publication (repeatable)
  --from-mirror FROM_MIRROR
                        mirror or mirror-group selector to derive snapshot names from
  --snapshot-suffix SNAPSHOT_SUFFIX
                        suffix to append to each selected mirror name when deriving snapshot names
  --progress            display publish progress on stderr while building the replacement publication
  --config CONFIG       path to the AMP TOML config
  --format {text,json}  result output format
```

### `amp publish list`

```text
usage: amp publish list [-h] [--for-mirror FOR_MIRROR] [--config CONFIG] [--format {text,json}]
                        [--details]

options:
  -h, --help            show this help message and exit
  --for-mirror FOR_MIRROR
                        filter publications to those whose active snapshots come from a mirror selector
  --config CONFIG       path to the AMP TOML config
  --format {text,json}  result output format
  --details             show full details for each publication in text output
```

### `amp publish show`

```text
usage: amp publish show [-h] name [--config CONFIG] [--format {text,json}]

positional arguments:
  name                  publication name

options:
  -h, --help            show this help message and exit
  --config CONFIG       path to the AMP TOML config
  --format {text,json}  result output format
```

### `amp publish revisions`

```text
usage: amp publish revisions [-h] name [--config CONFIG] [--format {text,json}]

positional arguments:
  name                  publication name

options:
  -h, --help            show this help message and exit
  --config CONFIG       path to the AMP TOML config
  --format {text,json}  result output format
```

### `amp publish rollback`

```text
usage: amp publish rollback [-h] name [--to-revision TO_REVISION] [--config CONFIG] [--format {text,json}]

positional arguments:
  name                  publication name

options:
  -h, --help            show this help message and exit
  --to-revision TO_REVISION
                        revision to reactivate
  --config CONFIG       path to the AMP TOML config
  --format {text,json}  result output format
```

### `amp publish cleanup`

```text
usage: amp publish cleanup [-h] name [--revision REVISIONS] [--config CONFIG] [--format {text,json}]

positional arguments:
  name                  publication name

options:
  -h, --help            show this help message and exit
  --revision REVISIONS  inactive revision to remove in addition to auto-cleaned broken history (repeatable)
  --config CONFIG       path to the AMP TOML config
  --format {text,json}  result output format
```

### `amp publish drop`

```text
usage: amp publish drop [-h] name [--skip-cleanup] [--force-drop] [--config CONFIG] [--format {text,json}]

positional arguments:
  name                  publication name

options:
  -h, --help            show this help message and exit
  --skip-cleanup        remove publication metadata and active link but leave revision directories on disk
  --force-drop          drop publication metadata even if filesystem cleanup fails
  --config CONFIG       path to the AMP TOML config
  --format {text,json}  result output format
```

### `amp api serve`

```text
usage: amp api serve [-h] [--config CONFIG] [--host HOST] [--port PORT] [--format {text,json}]

options:
  -h, --help            show this help message and exit
  --config CONFIG       path to the AMP bootstrap config
  --host HOST           host interface to bind (defaults to [api].host)
  --port PORT           TCP port to bind (defaults to [api].port)
  --format {text,json}  startup output format
```

### `amp serve`

```text
usage: amp serve [-h] [--config CONFIG] [--host HOST] [--port PORT] [--format {text,json}]

options:
  -h, --help            show this help message and exit
  --config CONFIG       path to the AMP TOML config
  --host HOST           host interface to bind
  --port PORT           TCP port to bind (use 0 for an ephemeral port)
  --format {text,json}  startup output format
```

### `amp backup create`

```text
usage: amp backup create [-h] [--config CONFIG] [--name NAME] [--format {text,json}]

options:
  -h, --help            show this help message and exit
  --config CONFIG       path to the AMP TOML config
  --name NAME           name a backup to keep it out of automatic pruning
  --format {text,json}  result output format
```

Schedule `amp backup create` without `--name` to apply `[backup].retention_count` after each
successful backup. Use a descriptive `--name` for manual backups you want to keep. Named
backups neither trigger pruning nor count toward retention. The JSON result lists any
removed directory names in `pruned_backups`.

### `amp backup restore`

```text
usage: amp backup restore [-h] [--config CONFIG] [--force] [--format {text,json}] backup_dir

positional arguments:
  backup_dir            path to the backup directory

options:
  -h, --help            show this help message and exit
  --config CONFIG       target path for the restored AMP TOML config
  --force               overwrite existing config and database paths
  --format {text,json}  result output format
```

### `amp reconcile`

```text
usage: amp reconcile [-h] [--config CONFIG] [--format {text,json}]

options:
  -h, --help            show this help message and exit
  --config CONFIG       path to the AMP TOML config
  --format {text,json}  result output format
```

If `amp reconcile` reports an interrupted publication activation, let any running publisher finish
or wait for its lease to expire, then run `amp maintenance repair --publication-links`. Repair
restores the symlink to the last committed revision (or removes an uncommitted first-publish link);
it does not discard rollback history. Publication activation recovery upgrades existing AMP
databases in place. Before upgrading a deployed installation, pause writers and back up the
database, config, and publication tree; older AMP binaries cannot open the migrated database.

### `amp maintenance repair`

```text
usage: amp maintenance repair [-h] [--config CONFIG] [--publication-links] [--publication-roots] [--staging] [--temp]
                              [--orphaned-revisions] [--stale-operations] [--all] [--format {text,json}]

options:
  -h, --help            show this help message and exit
  --config CONFIG       path to the AMP TOML config
  --publication-links   repair missing or drifted publication symlinks
  --publication-roots   rebase publication roots in the database to the current publish_path/.revisions layout
  --staging             remove stale files under publish/.staging
  --temp                remove leftover files under temp_path, preserving dispatcher status reports
  --orphaned-revisions  remove revision directories not referenced by publication history
  --stale-operations    mark stale running operations as failed when they exceed the lock TTL
  --all                 apply all supported safe repair actions
  --format {text,json}  result output format
```

Orphan cleanup only considers real revision roots at `publish/.revisions/<publication>/r<number>`.
It does not scan inside revisions or remove roots referenced by successful history, active
publications, pending activations, or live publication symlinks.

`amp reconcile` does not report mirror dispatcher status JSON files in `temp_path/dispatcher-status/`
as leftovers. `amp maintenance repair --temp` and `--all` preserve these reports while still
removing leftover artifacts, including incomplete status writes.

### `amp verify`

`amp verify` also emits a structured completion summary through the configured `[logging]` destination and level. That logging is separate from `--progress`, which still writes stage progress to stderr.

```text
usage: amp verify [-h] [--config CONFIG] [--format {text,json}] [--progress]

options:
  -h, --help            show this help message and exit
  --config CONFIG       path to the AMP TOML config
  --format {text,json}  result output format
  --progress            display stage-based progress bars on stderr while verifying
```

### `amp db cleanup`

`amp db cleanup` is a pool-reference cleanup command, not a full verifier. By default it uses the database to find `pool_blobs` rows that are no longer referenced by mirrors, snapshots, or repositories and then removes those pool files. It does **not** checksum every pool blob, walk publication revision trees, or inspect hardlinks under `publish_path`.

Use it after destructive metadata cleanup when you want to reclaim pool space: for example after `amp mirror drop`, `amp mirror purge`, `amp snapshot drop`, or repository removals. It is usually **not** necessary after `amp publish cleanup`, because publication revision cleanup already removes revision trees and does not change pool blob references.

The default mode is the recommended path for large mirrors because it stays DB-first. Add `--scan-orphans` when you want a slower full walk of `pool_path` to find stray on-disk files that are missing from `pool_blobs`, such as after interrupted manual filesystem changes or when `amp verify` reports orphaned pool blobs. Add `--progress` on long runs to show the cleanup stage and elapsed time on stderr; Ctrl-C now cancels cleanup cleanly instead of leaving a long-running `db_cleanup` operation behind. The final cleanup step now reports both file removal and metadata-pruning batches so progress does not appear complete before the `pool_blobs` rows have actually been deleted.

Successful cleanup runs also emit a structured summary through the configured `[logging]` destination and level.

```text
usage: amp db cleanup [-h] [--config CONFIG] [--dry-run] [--scan-orphans] [--progress] [--verbose] [--format {text,json}]

options:
  -h, --help            show this help message and exit
  --config CONFIG       path to the AMP TOML config
  --dry-run             report what would be removed without deleting anything
  --scan-orphans        walk pool_path for files missing from pool_blobs (slower on large mirrors)
  --progress            display cleanup progress on stderr and allow responsive Ctrl-C cancellation
  --verbose             include individual cleanup candidates in the output
  --format {text,json}  result output format
```

### `amp db reset`

```text
usage: amp db reset [-h] [--config CONFIG] [--execute] [--skip-mirror-sync] [--progress] [--format {text,json}]

options:
  -h, --help            show this help message and exit
  --config CONFIG       path to the AMP TOML config
  --execute             delete the database and rebuild runtime metadata instead of only previewing the reset
  --skip-mirror-sync    reindex pool blobs but skip mirror resync after recreating the database
  --progress            display stage-based progress on stderr while executing the reset
  --format {text,json}  result output format
```

## Notes on command evolution

AMP is still under active development. When the CLI changes, this guide should be updated alongside the parser in `src/amp/cli.py` so the examples, command list, and option reference stay in sync.
