# watchtower-next — Implementation Plan

A Python replacement for Watchtower that keeps Podman or Docker Compose projects
up to date by rebuilding from Compose files rather than runtime state.

## Goals

- Auto-update Compose-managed containers with per-project exclusions.
- Preserve existing Linux/Podman behavior while supporting Docker on Linux and
  macOS.
- Recreate from Compose files to avoid Watchtower's configuration-drift failures.
- Require an explicit `container_name` match against a running container.
- Keep the updater standard-library-only and Python 3.11+.
- Provide log-file observability, per-project failure isolation, systemd user
  units on Linux, and a launchd template on macOS.

## Deliverables

```text
watchtower-next/
├── watchtower_next.py        # single-file CLI and runtime adapter
├── config.toml.example       # documented sample configuration
├── config.toml               # local configuration (gitignored)
├── systemd/                  # Linux user service and timer
├── launchd/                  # macOS user LaunchAgent template
├── tests/                    # standard-library unit tests
├── .venv/                    # isolated environment (gitignored)
├── logs/                     # development logs (gitignored; macOS uses ~/Library/Logs)
└── README.md
```

## Configuration (`config.toml`)

| Key | Default | Meaning |
|---|---|---|
| `base_dir` | required | Immediate subdirectories containing Compose projects. |
| `container_engine` | `podman` | `podman` or `docker`; optional for backward compatibility. |
| `docker_host` | unset | Optional Docker socket, especially useful under launchd. |
| `compose_file_regex` | `compose.(yaml|yml)` | Case-insensitive Compose filename match. |
| `exclude_patterns` | `[]` | Project/path regexes to skip. |
| `compose_command` | `<engine> compose` | Optional Compose command override. |
| `log_dir` | `./logs` | Dated run-log directory. |
| `log_retention_days` | `30` | Log retention window. |
| `post_update_wait_seconds` | `10` | Delay before running-state verification. |
| `auto_rollback` | `false` | Tag old images and restore them after failed startup. |
| `rollback_tag_cleanup` | `true` | Remove rollback tags after success. |
| `no_pull_projects` | `[]` | Locally built projects to skip pulling. |
| `ignore_buildable` | Docker: true; Podman: false | Use Docker's `--ignore-buildable` pull option. |
| `digest_check` | `true` | Podman compares registry digests via Skopeo; Docker safely falls back to pulling. |

## Per-run behavior

1. Scan `base_dir` one level deep for Compose files.
2. Extract explicit `container_name` values using the existing regex parser.
3. Enumerate running containers through the selected engine.
4. Cross-reference projects and apply exclusions.
5. Optionally tag rollback images, pull registry images, and recreate each
   matched project. Docker pulls ignore buildable/local-only images by default.
6. Detect image drift and use `--force-recreate` when needed.
7. Verify named containers are running; optionally restore previous image tags.
8. Isolate failures per project, log the result, and return non-zero on failure
   or rollback.

## CLI

- `--config PATH` — alternate configuration file.
- `--dry-run` — print planned actions without executing them.
- `--verbose` — include command output.

## Scheduling

- Linux: retain `systemd/watchtower-next.service` and
  `systemd/watchtower-next.timer` as user units.
- macOS: use `launchd/watchtower-next.plist` as a user LaunchAgent template.
  Adjust its checkout, Python, log, and Docker socket paths before installation.
  Colima must be running and the user must be logged in.

## Verification checklist

- [x] Unit tests cover Podman defaults, Docker host propagation, safe Docker
  digest fallback, image existence, and local-build pull behavior.
- [ ] Dry-run scan and cross-reference against the real `~/containers` layout.
- [ ] Live update of one low-risk project succeeds and is logged.
- [ ] Failure isolation and rollback are exercised on a disposable project.
- [ ] Linux systemd and macOS launchd scheduling are validated on their respective
  hosts.
- [ ] Log retention removes old logs.

## Non-goals

Push notifications, image/container pruning, Quadlet integration, and healthcheck-
driven actions beyond the current running-state verification.
