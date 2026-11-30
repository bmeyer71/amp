# Installing AMP with uv

## Prerequisites

AMP is designed for a single self-hosted Linux node and requires:

1. Python 3.11+
2. [`uv`](https://docs.astral.sh/uv/)
3. `gpg`, `gpgv`, `gzip`, and `rsync`
4. A writable data root for the SQLite database, package pool, publish tree, logs, temp files, and backups
5. `logrotate` if you enable the managed log rotation timer

On Debian or Ubuntu:

```bash
sudo apt-get update
sudo apt-get install -y python3 python3-venv gnupg gpgv gzip rsync logrotate
curl -LsSf https://astral.sh/uv/install.sh | sh
```

With `--progress`, AMP writes step-oriented progress output to stderr. `amp mirror sync --progress` and `amp verify --progress` both show labels such as `Step 2/4`, progress totals, remaining work, and per-step elapsed time; byte-heavy phases such as large downloads and large pool checksum scans also include byte-based progress.

## Install AMP from this repository

### Option 1: install the CLI as a uv-managed tool

```bash
git clone <your-repo-url> amp
cd amp
uv tool install --from . amp
```

That gives you a globally invokable `amp` command managed by uv.

### Option 2: run from a checked-out repository

```bash
git clone <your-repo-url> amp
cd amp
uv sync
uv run amp --help
```

This is the best option when you are actively developing or testing AMP from source.

For contributor tooling:

```bash
uv sync --extra dev
uv run tox
```

## Choose `amp init` vs `amp install`

Both commands establish AMP's canonical config/runtime state, but they target different starting workflows.

| Command | Best for | What it creates |
| --- | --- | --- |
| `amp init` | Manual setup when you want to hand-edit config and manage deployment files yourself | One starter `amp.toml`, runtime directories, and the baseline SQLite state |
| `amp install` | Scaffolded setup when you want AMP to generate deployment-oriented assets for you | A bootstrap config, a full seed/export config, the canonical SQLite config, automation service/timer assets, log rotation service/timer plus config, a starter automation script, an Nginx example, and optionally the API service |

In practice, you normally choose **one** of these starting points:

1. Use `amp init` if you want the smallest/manual bootstrap flow.
2. Use `amp install` if you want AMP to scaffold deployment assets.

If you already ran `amp install`, you usually do **not** need to run `amp init` first, because `install` already performs the core bootstrap/import work.

## Option A: initialize the runtime manually with `amp init`

Create a starter configuration and the on-disk runtime layout:

```bash
amp init --config ./amp.toml
```

In the default flow, that starter file is also the seed document AMP imports into the canonical DB-backed config store on first use.

Then validate what AMP will use:

```bash
amp config validate --config ./amp.toml
amp config show --config ./amp.toml --format json
```

If you later edit `amp.toml` manually, re-import it explicitly:

```bash
amp config import --config ./amp.toml
```

That import step now also refreshes the generated deployment artifacts for the current config. If the imported config changes the API service, automation timer, log rotation timer/config, or Nginx example, review the reported notices, daemon-reload/restart the affected user services, and copy the updated Nginx example into place before reloading Nginx.

If you want to rewrite `amp.toml` from the canonical DB-backed config instead, use:

```bash
amp config sync --config ./amp.toml --to-file
```

This path is best when you want to control the config and deployment setup yourself rather than having AMP generate service/timer/Nginx assets.

## Option B: generate bootstrap plus deployment assets with `amp install`

If you want AMP to generate a small bootstrap config, a full seed/export config, user-scoped systemd assets, log rotation assets, a starter automation script, and an Nginx example in one step, use:

```bash
amp install \
  --automation-timer-frequency daily \
  --automation-timer-time 03:00:00 \
  --nginx-protocol https \
  --non-interactive \
  --format json
```

Interactive `amp install` now asks for the config path and the AMP data root path first. After that, it asks for the bootstrap/export config file names using the existing defaults (`amp.bootstrap.toml` and `amp.toml`). In non-interactive mode, use `--bootstrap-config`, `--export-config`, and `--data-root` when you want those locations to differ; `--path` remains an optional shorthand for the config-file base directory.

`amp install` overlaps with `amp init` in one important way: it still creates the canonical config/runtime foundation. The difference is that it also writes deployment scaffolding, so it is the better starting point when you want user services, timers, log rotation, automation script stubs, and an Nginx example generated for you.

That default flow leaves the API disabled. If you also want the user-scoped API service and the `/api/` reverse-proxy block in the generated Nginx example, enable the API explicitly:

```bash
amp install \
  --enable-api \
  --automation-timer-frequency daily \
  --automation-timer-time 03:00:00 \
  --nginx-protocol https \
  --non-interactive \
  --format json
```

Interactive mode prompts for the same values and defaults the API to off:

```bash
amp install
```

Interactive mode now asks for the config path, the AMP data root path, then the bootstrap/export config file names and the remaining settings.

By default, the installer writes the config files, starter automation script, and Nginx example under the selected config path, and uses `./var/amp` relative to that config path for the data root unless you choose a different data location:

1. a bootstrap config such as `amp.bootstrap.toml`,
2. a full seed/export config such as `amp.toml`,
3. an imported canonical config document in SQLite,
4. a user-scoped automation service plus timer under `~/.config/systemd/user/`,
5. a user-scoped log rotation service plus timer under `~/.config/systemd/user/`,
6. a logrotate config such as `./amp-logrotate.conf` beside the other config files,
7. a starter automation script such as `./amp-automation.sh`, and
8. an Nginx example such as `./amp-nginx.conf` for serving a `/debian/` publication root plus `/keys/` from `publish_path`.

When `--enable-api` is set, the installer also writes the user-scoped `amp-api.service` unit and adds a deny-by-default `/api/` location plus a commented authenticated proxy example to the Nginx file. The Nginx example always serves a `/debian/` publication path and a `/keys/` directory rooted inside `publish_path`; rename `/debian` if your live publication uses a different root. The API block is conditional and intentionally requires manual auth/proxy enablement.

The generated `amp-api.service` and `amp-automation.sh` intentionally reference `amp.bootstrap.toml`, not `amp.toml`. That bootstrap file is the stable locator for the canonical DB-backed config plus the mutable export file path, so it is safer for long-lived services than pointing directly at the export TOML.

The generated `amp-api.service` is also self-contained now: it resolves the current `amp` executable to an absolute path when `amp install` or a later deployment rewrite renders the unit. That avoids failures when the user service manager PATH does not include the uv tool shim directory.

The generated `amp-logrotate.service` and `amp-logrotate.timer` rotate `logging.file_path` daily by default, keep `14` archives to start with, and use a generated `amp-logrotate.conf` file that stays in the same directory as the bootstrap/export config files unless you override it in `[deployment]`.
`amp install` generates these artifacts even when `logrotate` is unavailable and prints a notice.
Install `logrotate` before enabling the timer; it is not needed to generate artifacts.

The generated `amp-automation.sh` uses `amp mirror update` in its scheduled example and includes commented publication cleanup, snapshot cleanup, verification, and both fast plus full-scan `amp db cleanup` examples with `--progress` as a starting point for recurring maintenance.

Common timer examples:

```bash
# Every day at 03:00
amp install \
  --automation-timer-frequency daily \
  --automation-timer-time 03:00:00

# Weekdays at 03:15
amp install \
  --automation-timer-frequency 'Mon..Fri' \
  --automation-timer-time 03:15:00

# Every hour at minute 15 with a raw systemd OnCalendar override
amp install \
  --automation-timer-on-calendar '*-*-* *:15:00'
```

Nginx protocol examples:

```bash
# HTTP only
amp install --nginx-protocol http

# HTTPS only
amp install --nginx-protocol https

# Listen on both 80 and 443 in the generated example
amp install --nginx-protocol both
```

AMP now assumes the account running `amp install` is the same account that will run the user services. A dedicated Linux account is still recommended for production, but you create and switch to that account yourself before running the installer instead of asking AMP to `useradd` it.

The generated user units require linger so the user service manager can run outside an interactive login session:

```bash
sudo loginctl enable-linger "$USER"
systemctl --user daemon-reload
systemctl --user enable --now amp-logrotate.timer
systemctl --user enable --now amp-automation.timer
```

You may also need to add the following to your `.profile` or `.bash_profile` for systemd to recognize the user service manager:

```bash
export XDG_RUNTIME_DIR=/run/user/$(id -u)
```

If you enabled the API:

```bash
systemctl --user enable --now amp-api.service
```

Review the generated Nginx example, then copy it into your system Nginx config tree (for example `/etc/nginx/sites-available/`) and adapt the `/debian` publication path, `/keys` key directory, TLS, and auth settings for your environment. When `nginx_protocol` includes HTTPS, AMP renders `listen 443 ssl;` plus a separate `http2 on;` directive and placeholder `ssl_certificate` / `ssl_certificate_key` paths that you should replace with your real certificate paths before enabling the site. The shipped API example returns `403` until you replace the commented proxy block with an authenticated reverse-proxy configuration.

## Remove an AMP workspace with `amp uninstall`

`amp uninstall` is a preview-first destructive workflow, similar to `amp db reset` or `amp mirror purge`.

Start with a preview:

```bash
amp uninstall --config /srv/amp/amp.bootstrap.toml --format json
```

If you kept the default installer filenames in another config directory, `--path /srv/amp` is a shorthand for the same lookup. If you used the manual `amp init` flow instead of `amp install`, or if you chose custom config filenames, point `--config` at the exact bootstrap or export file instead.

The preview shows:

1. which runtime directories and generated files would be removed,
2. whether destructive confirmation is required,
3. which published entries are present under `publish_path`, and
4. which AMP-managed user systemd units would be stopped and disabled.

When the plan matches what you want, re-run with `--execute`:

```bash
amp uninstall --config /srv/amp/amp.bootstrap.toml --execute --format json
```

During execution, AMP first stops and disables any managed user systemd units (the automation service, automation timer, log rotation service, log rotation timer, and API service if enabled), then reloads the user systemd daemon, then pre-cleans the published output tree before deleting the broader runtime paths. That ordering ensures units do not linger after their unit files are gone and avoids leaving publication symlinks/revision trees behind.

## Create a signing key for published repositories

If you want AMP to sign published repositories, create a dedicated signing key first.

An interactive flow similar to Aptly's tutorial works well:

```bash
gpg --full-generate-key
```

Typical choices:

1. **Key type:** `RSA and RSA`
2. **Key size:** `4096`
3. **Expiration:** your preferred policy
4. **User ID:** something explicit like `AMP Repo Signing <repo@example.com>`

Find the key ID you want AMP to use:

```bash
gpg --list-secret-keys --keyid-format=long
```

Then enable signing in `amp.toml`:

```toml
[signing]
enabled = true
key_id = "FULL_FINGERPRINT_OR_LONG_KEY_ID"
gpg_binary = "gpg"
home_dir = "/home/amp/.gnupg"
```

If `home_dir` is omitted, AMP uses the current process environment. Prefer a full fingerprint or long key ID over the last 8 characters so `gpg --local-user` selects the intended key unambiguously.

## Create a trusted keyring for upstream mirror verification

For `verify_signatures = true`, AMP expects a per-mirror trusted keyring file. This is intentionally explicit so you know exactly which archive keys are trusted.

The Aptly mirror tutorial shows the prompt:

> Looks like your keyring with trusted keys is empty. You might consider importing some keys.

For Debian or Ubuntu mirrors, create a dedicated imported keyring the same way:

```bash
sudo install -d -m 0755 /etc/amp/keyrings

sudo gpg --no-default-keyring \
  --keyring /usr/share/keyrings/debian-archive-keyring.gpg \
  --export \
  | sudo gpg --no-default-keyring \
      --keyring /etc/amp/keyrings/debian-mirror-archive-keyring.gpg \
      --import
```

For Ubuntu, replace the source keyring path with:

```bash
/usr/share/keyrings/ubuntu-archive-keyring.gpg
```

Then reference that imported keyring in the mirror section:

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

[[mirrors.debian.sources]]
url = "rsync://mirror.example.org/debian"
```

If you want one logical mirror entry to expand into several concrete mirrors, `suite` can also be a list. For example, `suite = ["trixie", "forky"]` would expose `debian-trixie` and `debian-forky` to the CLI.

When `security_url` is set, AMP also mirrors `<suite>-security` from that separate archive URL. For the example above, AMP pulls `bookworm` from the main archive and `bookworm-security` from the security archive, then merges both into the same AMP mirror.

If you need `main`, `updates`, `security`, or `backports` to stay isolated — especially when some channels only support `https` while others support `rsync` — prefer channelized mirrors in `amp.toml`:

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
name = "security"
suite = "bookworm-security"
transport = "https"

[[mirrors.debian.channels.sources]]
url = "https://security.debian.org/debian-security"
```

To give one channel multiple equivalent peers, repeat `[[mirrors.debian.channels.sources]]` for that channel. Keep `url` as a single string per source entry, not a list, and keep those source entries together before the next `[[mirrors.debian.channels]]` block. AMP evaluates peers in the order you declare them by default, but you can set that channel's `leader_url` to pin a specific preferred leader candidate. Later peers are admitted only if their verified Release content matches exactly.

AMP expands that into separate concrete mirrors such as `debian-main` and `debian-security`, so each channel can be synced independently with its own transport and upstream URL.

To publish those channel mirrors in one Debian-style repository root, create one snapshot per channel and publish them together:

```bash
amp mirror sync debian-main --config ./amp.toml
amp mirror sync debian-security --config ./amp.toml

amp snapshot create bookworm-main-20260607 --from-mirror debian-main --config ./amp.toml
amp snapshot create bookworm-security-20260607 --from-mirror debian-security --config ./amp.toml

amp publish apply debian \
  --snapshot bookworm-main-20260607 \
  --snapshot bookworm-security-20260607 \
  --config ./amp.toml
```

That yields a single publication root with separate suite trees:

```text
debian/
  dists/
    bookworm/
    bookworm-security/
  pool/
```

If you want AMP to derive the per-channel snapshot names from one shared suffix, you can use the shorthand workflow instead:

```bash
amp snapshot create 20260607 --from-mirror debian --config ./amp.toml
amp publish apply debian --from-mirror debian --snapshot-suffix 20260607 --config ./amp.toml
```

That creates and then publishes snapshot names like `debian-main-20260607` and `debian-security-20260607` automatically.

When you want to remove that shorthand-generated set later, use the same suffix-driven selector flow:

```bash
amp snapshot drop 20260607 --from-mirror debian --config ./amp.toml
```

## Suggested first-time workflow

```bash
amp init --config ./amp.toml
amp config validate --config ./amp.toml
amp mirror create debian \
  --source-url rsync://mirror.example.org/debian \
  --suite bookworm \
  --component main \
  --architecture amd64 \
  --transport rsync \
  --security-url rsync://security.example.org/debian-security \
  --keyring /etc/amp/keyrings/debian-mirror-archive-keyring.gpg \
  --config ./amp.toml
amp mirror update debian --config ./amp.toml --progress
amp snapshot create bookworm-20260605 --from-mirror debian --config ./amp.toml
amp publish apply stable bookworm-20260605 --config ./amp.toml --progress
amp verify --config ./amp.toml --progress
```

When signing is enabled, `amp publish apply` performs the signing step near the end of the publish workflow: AMP first writes the staged repository metadata, including `Packages` / `Sources` plus `.gz` and `.xz` variants and component-level `Release` files under each `binary-*` / `source` directory, then signs `dists/<suite>/Release`, producing `InRelease` and `Release.gpg`, and finally swaps the staged publication into place. Add `--progress` to show stage-based stderr progress while the publication is being materialized.

When you want to replace the snapshots behind an existing publication without changing its path, use `amp publish switch` with the same publication name and a new snapshot or snapshot set. AMP keeps the publication root stable, records a new revision, and atomically swaps the live symlink to the replacement content.

For destructive mirror cleanup, start with `amp mirror purge <selector> --config ./amp.toml --format json` to preview the derived snapshots and publications that would be affected. Re-run with `--execute` plus `--switch-publications` and/or `--drop-publications` once the plan matches what you want, and then follow with `amp db cleanup` if the preview indicates blob cleanup is recommended. Use the default DB-driven cleanup after drop operations when you want to reclaim pool space quickly, add `--progress` for long-running cleanup visibility, and reserve `amp db cleanup --scan-orphans` for occasional full pool sweeps or when `amp verify` reports orphaned pool blobs.

Because AMP is still in active development, schema changes may occasionally favor a fresh database over carrying forward every older dev-only migration path. When that happens, use:

```bash
amp db reset --config ./amp.toml --format json
amp db reset --config ./amp.toml --format json --execute --progress
```

The preview shows which database and publication artifacts will be removed. The execute step deletes the SQLite database, clears published output, recreates the baseline schema, reindexes valid content-addressed pool blobs from disk, and resyncs configured mirrors unless you pass `--skip-mirror-sync`. Add `--progress` to show stage-based stderr progress while the reset runs. Snapshot, repository, and publication metadata are intentionally discarded during the reset.

## Quickly test a published repository over HTTP

After `amp publish apply`, you can serve the published tree with AMP's built-in test server:

```bash
amp serve --config ./amp.toml --host 127.0.0.1 --port 8080
```

That serves `publish_path` directly, so a publication named `stable` would be reachable under:

```text
http://127.0.0.1:8080/stable/
```

## Run the FastAPI service

Once the config is initialized, you can run the API directly:

```bash
amp api serve --config ./amp.toml
```

Or with a dedicated bootstrap config from the installer:

```bash
amp api serve --config ./amp.bootstrap.toml
```

If you used `amp install`, remember that the installer defaults `[api].enabled` to `false`; pass `--enable-api` during install or update the canonical config later before you rely on the generated API service unit. The API defaults come from `[api]` in the effective config. In the default config they bind to `127.0.0.1:8081`, which is intended to sit behind Nginx or a similar reverse proxy rather than be exposed directly. Protect `/api/` with something like Nginx `auth_basic`, an auth gateway, or another front-door control. AMP serves the FastAPI app with Granian. The generated service uses `amp.bootstrap.toml` on purpose so it can resolve the canonical DB-backed config reliably even though the mutable export config may be rewritten over time.

Once it is running, start with:

```text
/api
/api/docs
/api/openapi.json
```

For the current endpoint catalog, see [`api.md`](./api.md).

The non-production warning applies to `amp serve`, not `amp api serve`. The FastAPI service is the deployment-oriented HTTP interface, but it should still stay behind Nginx or another authenticated reverse proxy instead of being exposed directly.

## Configure an APT client to use a published repository

The examples below assume:

1. AMP signing is enabled for the publication.
2. The publication is reachable at `https://repo.example.org/debian/`.
3. The published suite is `bookworm` and the published component is `main`.

### Export the public signing key from the AMP host

Run this on the AMP host, or wherever the secret signing key is available:

```bash
install -d -m 0755 /path/to/publish/keys
gpg --armor --export FULL_FINGERPRINT_OR_LONG_KEY_ID \
  > /path/to/publish/keys/amp-repo-signing.asc
```

With the generated Nginx example, that file is served as `https://repo.example.org/keys/amp-repo-signing.asc`. Only the public key belongs on clients.

### Install the key and add the source on a client

```bash
sudo install -d -m 0755 /etc/apt/keyrings
curl -fsSL https://repo.example.org/keys/amp-repo-signing.asc \
  | gpg --dearmor \
  | sudo tee /etc/apt/keyrings/amp-repo.gpg >/dev/null
sudo chmod 0644 /etc/apt/keyrings/amp-repo.gpg

echo "deb [signed-by=/etc/apt/keyrings/amp-repo.gpg] https://repo.example.org/debian/ bookworm main" \
  | sudo tee /etc/apt/sources.list.d/amp-debian.list >/dev/null

sudo apt-get update
```

The source URL is the publication root AMP serves, not the `dists/` directory beneath it. For a publication named `debian`, point APT at `.../debian/` and let the `bookworm main` fields select `dists/bookworm/main`.

### Install the key and add a DEB822 source on a client

On newer Debian and Ubuntu systems, you can express the same repository in the newer DEB822 `.sources` format:

```bash
cat <<'EOF' | sudo tee /etc/apt/sources.list.d/amp-debian.sources >/dev/null
Types: deb
URIs: https://repo.example.org/debian/
Suites: bookworm
Components: main
Signed-By: /etc/apt/keyrings/amp-repo.gpg
EOF

sudo apt-get update
```

If clients also need source packages, change `Types: deb` to `Types: deb deb-src`.

### Multi-suite publications

If one AMP publication exposes several suites under one root, add one `deb` line per suite. For example, a `debian` publication that contains `bookworm`, `bookworm-updates`, `bookworm-security`, and `bookworm-backports` would use:

```bash
cat <<'EOF' | sudo tee /etc/apt/sources.list.d/amp-debian.list >/dev/null
deb [signed-by=/etc/apt/keyrings/amp-repo.gpg] https://repo.example.org/debian/ bookworm main
deb [signed-by=/etc/apt/keyrings/amp-repo.gpg] https://repo.example.org/debian/ bookworm-updates main
deb [signed-by=/etc/apt/keyrings/amp-repo.gpg] https://repo.example.org/debian/ bookworm-security main
deb [signed-by=/etc/apt/keyrings/amp-repo.gpg] https://repo.example.org/debian/ bookworm-backports main
EOF

sudo apt-get update
```

The DEB822 format can express the same multi-suite publication in a single stanza:

```bash
cat <<'EOF' | sudo tee /etc/apt/sources.list.d/amp-debian.sources >/dev/null
Types: deb
URIs: https://repo.example.org/debian/
Suites: bookworm bookworm-updates bookworm-security bookworm-backports
Components: main
Signed-By: /etc/apt/keyrings/amp-repo.gpg
EOF

sudo apt-get update
```

If clients also need source packages, add matching `deb-src` entries in the classic format or change `Types: deb` to `Types: deb deb-src` in the DEB822 stanza.
