# watchtower-next

A compose-file-based replacement for [Watchtower](https://containrrr.dev/watchtower/)
for **Podman on Linux** and **Docker on Linux or macOS**. It updates projects from
their Compose files instead of recreating containers from runtime state.

## Why

Watchtower recreates containers from runtime state through the Docker-compatible
API. That can cause configuration drift, permission errors, and broken logging.
`watchtower-next` instead runs, per project:

```bash
<engine> compose pull
<engine> compose up -d --remove-orphans
```

from the project directory. The engine is selected with `container_engine`:
`podman` (the default) or `docker`.

The updater also compares running container image IDs with the images resolved
from the Compose file and uses `--force-recreate` when needed. This preserves the
Podman behavior where `podman-compose` does not notice that a pull moved a tag to
a new image ID. Docker Compose can detect image changes itself, but the check is
retained for consistent behavior across both engines.

## How it works

1. Scans `base_dir` one level deep for Compose files matching a case-insensitive
   regex (default `compose.(yaml|yml)`, which also matches `docker-compose.yml`).
2. Extracts explicit `container_name` values from each Compose file.
3. Lists running containers through the selected engine.
4. Updates only projects with at least one matching running container. Other
   projects are skipped and logged; uncovered running containers are reported.
5. Applies `exclude_patterns` against the project directory or Compose path.
6. Optionally tags images with `<image>:<tag>-ROLLBACK` before pulling.
7. Pulls and recreates matched projects one at a time, then verifies that the
   named containers are running.
8. Optionally restores previous image tags and recreates the project if startup
   verification fails.
9. Isolates failures per project, writes dated logs under `logs/`, and returns a
   non-zero exit code if anything failed or was rolled back.

The current scanner intentionally requires explicit `container_name` values and
supports simple `${VAR}` expansion from the project `.env`. Projects using more
complex Compose interpolation should be normalized before enabling automatic
updates.

## Quick start

The updater itself uses only the Python standard library. Use a virtual environment
for the checkout and any test tooling; do not install packages into the system
Python.

```bash
cd ~/git/watchtower-next
uv venv --python 3.12 .venv       # or python3 -m venv .venv on Linux
cp config.toml.example config.toml
.venv/bin/python watchtower_next.py --dry-run
.venv/bin/python watchtower_next.py --verbose
```

Python 3.11 or newer is required for `tomllib`. On big-mac, the supplied launchd
template uses the checkout's `.venv/bin/python` explicitly so the scheduled job
also stays isolated from the system Python.

## Configuration

See [config.toml.example](config.toml.example) for the complete example.

| Key | Default | Meaning |
|---|---|---|
| `base_dir` | *(required)* | Scan root; immediate subdirectories only. `~/containers` works on Linux and macOS. |
| `container_engine` | `podman` | Container CLI: `podman` or `docker`. |
| `docker_host` | unset | Optional Docker daemon socket, useful for launchd/Colima. |
| `compose_file_regex` | `compose.(yaml|yml)` | Case-insensitive Compose filename regex. |
| `exclude_patterns` | `[]` | Regexes for projects to skip. |
| `compose_command` | `<engine> compose` | Optional Compose command override. |
| `log_dir` | `logs` | Directory for dated run logs; macOS user agents should use `~/Library/Logs/watchtower-next`. |
| `log_retention_days` | `30` | Log retention window. |
| `post_update_wait_seconds` | `10` | Delay before post-update verification. |
| `auto_rollback` | `false` | Tag images before pulling and restore them after failed startup. |
| `rollback_tag_cleanup` | `true` | Remove rollback tags after a verified successful update. |
| `no_pull_projects` | `[]` | Projects whose images are built locally; skip pull and recreate only. |
| `ignore_buildable` | `true` for Docker, `false` for Podman | Add `--ignore-buildable` to Docker pulls so local-build services do not break a mixed project. |
| `digest_check` | `true` | Skip pulls when registry digests match. Podman uses Skopeo; Docker currently falls back to pulling. Unavailable checks always fall back to pulling. |

For Docker Compose versions without `--ignore-buildable`, set
`ignore_buildable = false` and give local-build services an explicit
`pull_policy: never` in their Compose files.

### Docker on big-mac / Colima

A local configuration might look like:

```toml
base_dir = "~/containers"
container_engine = "docker"
docker_host = "unix:///Users/jorge/.colima/default/docker.sock"
digest_check = false  # Docker currently always pulls; Podman can use Skopeo.
ignore_buildable = true
```

The Docker socket and Compose command are both given the host explicitly when
`docker_host` is set, so scheduled jobs do not depend on the interactive shell's
Docker context. Colima must be running before the job starts.

## Scheduled tasks

### macOS: launchd

`launchd/watchtower-next.plist` is a template for a weekly Sunday 03:00 user LaunchAgent.
It is **not enabled automatically**. Adjust the repository, Python, log, and socket
paths for your checkout, then:

```bash
cd ~/git/watchtower-next
uv venv --python 3.12 .venv       # skip if the isolated environment exists
mkdir -p logs
cp launchd/watchtower-next.plist ~/Library/LaunchAgents/local.watchtower-next.plist
plutil -lint ~/Library/LaunchAgents/local.watchtower-next.plist
launchctl bootstrap "gui/$(id -u)" ~/Library/LaunchAgents/local.watchtower-next.plist
launchctl print "gui/$(id -u)/local.watchtower-next"
```

The supplied big-mac configuration writes per-run logs and launchd output under
`/Users/jorge/Library/Logs/watchtower-next/`. Adjust `log_dir` and the plist paths
for another user or checkout.

A user LaunchAgent requires a logged-in session and a running Colima VM. To stop
the schedule:

```bash
launchctl bootout "gui/$(id -u)" ~/Library/LaunchAgents/local.watchtower-next.plist
```

### Linux: systemd user units

The existing `systemd/watchtower-next.service` and
`systemd/watchtower-next.timer` remain the Linux scheduling path. The timer runs
as a user unit weekly on Sunday at 03:00 with persistent catch-up.

```bash
mkdir -p ~/.config/systemd/user
cp systemd/watchtower-next.service systemd/watchtower-next.timer \
  ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now watchtower-next.timer
loginctl enable-linger "$USER"   # needed for headless/logged-out operation
```

If the checkout is not at `~/git/watchtower-next`, adjust `ExecStart=` in the
service file. Verify with:

```bash
systemctl --user list-timers watchtower-next.timer
systemctl --user start watchtower-next.service
journalctl --user -u watchtower-next.service -n 50
```

To disable it:

```bash
systemctl --user disable --now watchtower-next.timer
rm ~/.config/systemd/user/watchtower-next.{service,timer}
systemctl --user daemon-reload
```

## Rollback / escape hatch

Automatic rollback is opt-in with `auto_rollback = true`. Before pulling, the
script tags the current image as `<image>:<tag>-ROLLBACK`. If the updated project
fails its running-state check, it restores the old tag and recreates the project.
Rollback cannot undo database migrations, volume changes, or other external
side effects.

Digest-pinned and variable-tag image references are skipped for rollback tagging.
With `rollback_tag_cleanup = true`, rollback tags are removed after a verified
successful update; set it to `false` to retain them longer.

Manual recovery uses the selected engine:

```bash
cd ~/containers/<project>
podman compose down       # Linux/Podman example
docker compose down       # Docker example
# Optionally pin the old image tag in the Compose file, then:
podman compose up -d      # or docker compose up -d
```

## Verification

Run the isolated unit test suite:

```bash
.venv/bin/python -m unittest discover -s tests -v
```

Before a live run, confirm that `--dry-run` lists the expected projects and
running-container matches. Each real run also writes
`logs/watchtower-next-YYYYMMDD-HHMMSS.log`.
