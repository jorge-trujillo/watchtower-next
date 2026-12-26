#!/usr/bin/env python3
"""watchtower-next: keep Podman or Docker Compose projects up to date.

A compose-file-based replacement for watchtower. Projects are pulled and
recreated from their compose files, avoiding the runtime-state drift that
caused permission errors and broken logging under watchtower.

Behavior:
  * Scans one level of subdirectories under ``base_dir`` for compose files
    whose names match a case-insensitive regex.
  * Extracts ``container_name`` values from each compose file.
  * Updates only projects with at least one currently running container.
  * Per project: ``<compose_command> pull`` then ``up -d --remove-orphans``,
    adding ``--force-recreate`` when a running container's image no longer
    matches the compose file's current image IDs (Podman Compose can require
    this check after a pulled update moves an image tag).
  * Failures are isolated per project; a summary and exit code report them.
"""

from __future__ import annotations

import argparse
import json
import logging
import re
import shlex
import subprocess
import sys
import time
import tomllib
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

DEFAULT_CONFIG_NAME = "config.toml"
DEFAULT_FILE_REGEX = r"compose.(yaml|yml)"
DEFAULT_CONTAINER_ENGINE = "podman"
SUPPORTED_CONTAINER_ENGINES = {"podman", "docker"}
DEFAULT_LOG_RETENTION_DAYS = 30
DEFAULT_POST_UPDATE_WAIT_SECONDS = 10
PULL_TIMEOUT_SECONDS = 1800
UP_TIMEOUT_SECONDS = 600
DIGEST_TIMEOUT_SECONDS = 120
LOG_FILE_GLOB = "watchtower-next-*.log"

CONTAINER_NAME_RE = re.compile(
    r"^\s*container_name:\s*[\"']?([\w.-]+)[\"']?\s*(?:#.*)?$"
)
IMAGE_REF_RE = re.compile(r"^\s*image:\s*[\"']?([^\s\"'#]+)[\"']?\s*(?:#.*)?$")
ENV_VAR_RE = re.compile(r"\$\{(\w+)\}")

EXIT_OK = 0
EXIT_FAILURES = 1
EXIT_SETUP_ERROR = 2

log = logging.getLogger("watchtower-next")


class ConfigError(Exception):
    """Raised when the configuration file is missing or invalid."""


@dataclass(frozen=True)
class ContainerRuntime:
    """Container CLI commands for one supported engine."""

    engine: str
    docker_host: str | None = None

    def command(self, *args: str) -> list[str]:
        command = [self.engine]
        if self.engine == "docker" and self.docker_host:
            command.extend(["--host", self.docker_host])
        command.extend(args)
        return command


@dataclass(frozen=True)
class Config:
    base_dir: Path
    file_regex: re.Pattern[str]
    exclude_patterns: tuple[re.Pattern[str], ...]
    compose_command: tuple[str, ...]
    log_dir: Path
    log_retention_days: int
    post_update_wait_seconds: int
    auto_rollback: bool = False
    rollback_tag_cleanup: bool = True
    no_pull_projects: tuple[str, ...] = ()
    digest_check: bool = True
    dry_run: bool = False
    container_engine: str = DEFAULT_CONTAINER_ENGINE
    docker_host: str | None = None
    ignore_buildable: bool = False

    @property
    def runtime(self) -> ContainerRuntime:
        return ContainerRuntime(self.container_engine, self.docker_host)


@dataclass
class Project:
    name: str
    compose_file: Path
    container_names: list[str] = field(default_factory=list)

    @property
    def directory(self) -> Path:
        return self.compose_file.parent


@dataclass
class RunStats:
    updated: int = 0
    unchanged: int = 0
    rolled_back: int = 0
    failed: int = 0
    skipped_unmatched: int = 0
    excluded: int = 0

    def summary(self) -> str:
        return (
            f"{self.updated} updated, {self.unchanged} unchanged, "
            f"{self.rolled_back} rolled back, {self.failed} failed, "
            f"{self.skipped_unmatched} skipped (no running match), "
            f"{self.excluded} excluded"
        )


# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------


def _resolve_path(config_file: Path, raw: str) -> Path:
    """Resolve *raw* relative to the config file's directory."""
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = config_file.parent / path
    return path


def load_config(config_file: Path, dry_run: bool) -> Config:
    if not config_file.is_file():
        raise ConfigError(f"config file not found: {config_file}")
    try:
        raw = tomllib.loads(config_file.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"invalid TOML in {config_file}: {exc}") from exc

    base_dir_raw = raw.get("base_dir")
    if not base_dir_raw:
        raise ConfigError("base_dir is required")
    base_dir = _resolve_path(config_file, str(base_dir_raw))
    if not base_dir.is_dir():
        raise ConfigError(f"base_dir is not a directory: {base_dir}")

    try:
        file_regex = re.compile(
            str(raw.get("compose_file_regex", DEFAULT_FILE_REGEX)), re.IGNORECASE
        )
        exclude_patterns = tuple(
            re.compile(str(pattern)) for pattern in raw.get("exclude_patterns", [])
        )
    except re.error as exc:
        raise ConfigError(f"invalid regex in config: {exc}") from exc

    container_engine = str(
        raw.get("container_engine", DEFAULT_CONTAINER_ENGINE)
    ).lower()
    if container_engine not in SUPPORTED_CONTAINER_ENGINES:
        supported = ", ".join(sorted(SUPPORTED_CONTAINER_ENGINES))
        raise ConfigError(
            f"unsupported container_engine {container_engine!r}; expected {supported}"
        )
    docker_host_raw = raw.get("docker_host")
    docker_host = str(docker_host_raw).strip() if docker_host_raw else None
    default_compose_command = f"{container_engine} compose"
    compose_command = tuple(
        shlex.split(str(raw.get("compose_command", default_compose_command)))
    )
    if not compose_command:
        raise ConfigError("compose_command is empty")

    log_dir = _resolve_path(config_file, str(raw.get("log_dir", "logs")))
    log_retention_days = int(raw.get("log_retention_days", DEFAULT_LOG_RETENTION_DAYS))
    post_update_wait_seconds = int(
        raw.get("post_update_wait_seconds", DEFAULT_POST_UPDATE_WAIT_SECONDS)
    )
    auto_rollback = bool(raw.get("auto_rollback", False))
    rollback_tag_cleanup = bool(raw.get("rollback_tag_cleanup", True))
    no_pull_projects = tuple(str(p) for p in raw.get("no_pull_projects", []))
    digest_check = bool(raw.get("digest_check", True))
    ignore_buildable = bool(raw.get("ignore_buildable", container_engine == "docker"))

    return Config(
        base_dir=base_dir,
        file_regex=file_regex,
        exclude_patterns=exclude_patterns,
        compose_command=compose_command,
        log_dir=log_dir,
        log_retention_days=log_retention_days,
        post_update_wait_seconds=post_update_wait_seconds,
        auto_rollback=auto_rollback,
        rollback_tag_cleanup=rollback_tag_cleanup,
        no_pull_projects=no_pull_projects,
        digest_check=digest_check,
        ignore_buildable=ignore_buildable,
        dry_run=dry_run,
        container_engine=container_engine,
        docker_host=docker_host,
    )


# --------------------------------------------------------------------------
# Scanning and cross-referencing
# --------------------------------------------------------------------------


def extract_container_names(compose_file: Path) -> list[str]:
    """Pull ``container_name`` values out of a compose file without PyYAML."""
    names: list[str] = []
    text = compose_file.read_text(encoding="utf-8", errors="replace")
    for line in text.splitlines():
        match = CONTAINER_NAME_RE.match(line)
        if match:
            names.append(match.group(1))
    return names


def extract_image_refs(compose_file: Path) -> list[str]:
    """Pull unique ``image:`` references out of a compose file."""
    refs: list[str] = []
    text = compose_file.read_text(encoding="utf-8", errors="replace")
    for line in text.splitlines():
        match = IMAGE_REF_RE.match(line)
        if match and match.group(1) not in refs:
            refs.append(match.group(1))
    return refs


def split_image_ref(ref: str) -> tuple[str, str] | None:
    """Split an image reference into ``(base, tag)``.

    Returns ``None`` for digest-pinned references: a digest cannot drift on
    pull, so those images never need a rollback tag.
    """
    if "@" in ref:
        return None
    slash = ref.rfind("/")
    colon = ref.rfind(":")
    if colon > slash:
        return ref[:colon], ref[colon + 1 :]
    return ref, "latest"


def scan_projects(config: Config) -> list[Project]:
    """Find compose files one level under base_dir (BASE_DIR/*/file)."""
    projects: list[Project] = []
    for child in sorted(config.base_dir.iterdir(), key=lambda p: p.name):
        if not child.is_dir():
            continue
        matches = sorted(
            f
            for f in child.iterdir()
            if f.is_file() and config.file_regex.search(f.name)
        )
        if not matches:
            continue
        if len(matches) > 1:
            log.warning(
                "project %s has multiple compose file matches, using %s (ignored: %s)",
                child.name,
                matches[0].name,
                ", ".join(m.name for m in matches[1:]),
            )
        compose_file = matches[0]
        projects.append(
            Project(
                name=child.name,
                compose_file=compose_file,
                container_names=extract_container_names(compose_file),
            )
        )
    return projects


def match_exclusion(project: Project, config: Config) -> str | None:
    """Return the pattern that excludes this project, if any."""
    for pattern in config.exclude_patterns:
        if pattern.search(project.name) or pattern.search(str(project.compose_file)):
            return pattern.pattern
    return None


def list_running_containers(config: Config) -> dict[str, str]:
    """Return running containers as ``name -> id``."""
    result = subprocess.run(
        config.runtime.command("ps", "--format", "{{.Names}}\t{{.ID}}"),
        capture_output=True,
        text=True,
        timeout=60,
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"{config.container_engine} ps failed: {result.stderr.strip()}"
        )
    containers: dict[str, str] = {}
    for line in result.stdout.splitlines():
        name, _, container_id = line.partition("\t")
        if name:
            containers[name.strip()] = container_id.strip()
    return containers


# --------------------------------------------------------------------------
# Updating
# --------------------------------------------------------------------------


def _compose_command(config: Config) -> list[str]:
    """Return the Compose command, including an optional Docker host."""
    command = list(config.compose_command)
    if (
        config.container_engine == "docker"
        and config.docker_host
        and command
        and Path(command[0]).name == "docker"
        and "--host" not in command
        and "-H" not in command
    ):
        command = [command[0], "--host", config.docker_host, *command[1:]]
    return command


def _compose_args(config: Config, project: Project, *args: str) -> list[str]:
    return [*_compose_command(config), "-f", str(project.compose_file), *args]


def _log_result(label: str, result: subprocess.CompletedProcess[str]) -> None:
    output = (result.stdout + result.stderr).strip()
    for line in output.splitlines():
        log.debug("%s: %s", label, line)


# --------------------------------------------------------------------------
# Remote digest check
# --------------------------------------------------------------------------


def _podman_remote_image_digest(ref: str) -> str | None:
    """Return a Podman registry digest via Skopeo, if available."""
    try:
        result = subprocess.run(
            ["skopeo", "inspect", "--format", "{{.Digest}}", f"docker://{ref}"],
            capture_output=True,
            text=True,
            timeout=DIGEST_TIMEOUT_SECONDS,
        )
    except (subprocess.SubprocessError, OSError) as exc:
        log.debug("skopeo inspect unavailable for %s: %s", ref, exc)
        return None
    if result.returncode != 0:
        log.debug("skopeo inspect failed for %s", ref)
        return None
    digest = result.stdout.strip()
    return digest if digest.startswith("sha256:") else None


def remote_image_digests(config: Config, ref: str) -> set[str]:
    """Return trustworthy remote digests, or an empty set to force a pull.

    Podman retains the Skopeo-based optimization. Docker's local image metadata
    and manifest-list digests are not interchangeable across Docker versions,
    so Docker currently uses the safe always-pull path.
    """
    if config.container_engine == "docker":
        log.debug("Docker digest check unavailable; pulling %s instead", ref)
        return set()
    digest = _podman_remote_image_digest(ref)
    return {digest} if digest else set()


def local_image_digests(config: Config, ref: str) -> set[str]:
    """Digest values recorded in the local image's ``RepoDigests``."""
    try:
        result = subprocess.run(
            config.runtime.command(
                "image", "inspect", ref, "--format", "{{json .RepoDigests}}"
            ),
            capture_output=True,
            text=True,
            timeout=60,
        )
        if result.returncode != 0:
            return set()
        entries = json.loads(result.stdout)
    except (subprocess.SubprocessError, OSError, json.JSONDecodeError):
        return set()
    return {entry.split("@", 1)[1] for entry in entries if "@" in entry}


def images_are_current(config: Config, project: Project, refs: list[str]) -> bool:
    """True when every checkable *ref* already matches its registry digest.

    Refs this script cannot resolve (``${VAR}`` tags) force a pull; refs whose
    digest cannot be fetched also force a pull, so unavailable digest checks
    degrade to the safe always-pull behavior.
    """
    for ref in refs:
        if "${" in ref:
            return False
        remote_digests = remote_image_digests(config, ref)
        if not remote_digests:
            return False
        if remote_digests.isdisjoint(local_image_digests(config, ref)):
            log.info(
                "[%s] %s changed upstream (registry digests: %s)",
                project.name,
                ref,
                ", ".join(sorted(remote_digests)),
            )
            return False
    return True


# --------------------------------------------------------------------------
# Image drift detection
# --------------------------------------------------------------------------


def load_project_env(project: Project) -> dict[str, str]:
    """Parse ``KEY=VALUE`` pairs from the project's ``.env`` file.

    Mirrors what compose does when resolving ``${VAR}`` placeholders in
    image refs. Best effort: a missing file yields an empty mapping.
    """
    env: dict[str, str] = {}
    env_file = project.directory / ".env"
    if not env_file.is_file():
        return env
    text = env_file.read_text(encoding="utf-8", errors="replace")
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("export "):
            line = line[len("export "):].lstrip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if key:
            env[key] = value
    return env


def resolve_image_ref(ref: str, env: dict[str, str]) -> str | None:
    """Substitute ``${VAR}`` placeholders in *ref* using *env*.

    Returns ``None`` when a placeholder has no value, i.e. the reference
    cannot be resolved without compose's full environment.
    """
    parts: list[str] = []
    last = 0
    for match in ENV_VAR_RE.finditer(ref):
        var = match.group(1)
        if var not in env:
            return None
        parts.append(ref[last:match.start()])
        parts.append(env[var])
        last = match.end()
    parts.append(ref[last:])
    return "".join(parts)


def current_image_ids(config: Config, project: Project) -> set[str] | None:
    """Local image IDs the project's compose image refs currently point at.

    Returns ``None`` when any ref cannot be resolved (``${VAR}`` without a
    ``.env`` entry) or is not present locally, i.e. when staleness cannot
    be determined reliably.
    """
    env = load_project_env(project)
    ids: set[str] = set()
    for ref in extract_image_refs(project.compose_file):
        resolved = resolve_image_ref(ref, env)
        if resolved is None:
            return None
        try:
            result = subprocess.run(
                config.runtime.command(
                    "image", "inspect", resolved, "--format", "{{.ID}}"
                ),
                capture_output=True, text=True, timeout=60,
            )
        except (subprocess.SubprocessError, OSError):
            return None
        if result.returncode != 0:
            return None
        ids.add(result.stdout.strip())
    return ids


def containers_stale(config: Config, project: Project, running: dict[str, str]) -> bool:
    """True when a running container's image ID is not among the project's
    current compose image IDs.

    Podman Compose can require an explicit recreation after a pulled update
    moves an image tag to a new ID. Docker Compose also detects image changes;
    retaining the check keeps behavior consistent across both engines.
    """
    current_ids = current_image_ids(config, project)
    if current_ids is None:
        log.info(
            "[%s] cannot resolve every image ref; assuming recreation needed",
            project.name,
        )
        return True
    for name in project.container_names:
        if name not in running:
            continue
        try:
            result = subprocess.run(
                config.runtime.command("inspect", name, "--format", "{{.Image}}"),
                capture_output=True, text=True, timeout=60,
            )
        except (subprocess.SubprocessError, OSError):
            return True
        if result.returncode != 0:
            continue
        image_id = result.stdout.strip()
        if image_id not in current_ids:
            log.info(
                "[%s] %s runs a stale image (%s); recreating with "
                "--force-recreate",
                project.name,
                name,
                image_id[:12],
            )
            return True
    return False


def pull_images(config: Config, project: Project) -> None:
    args = ["pull"]
    if config.container_engine == "docker" and config.ignore_buildable:
        args.append("--ignore-buildable")
    cmd = _compose_args(config, project, *args)
    log.info("[%s] pulling: %s", project.name, shlex.join(cmd))
    if config.dry_run:
        return
    result = subprocess.run(
        cmd, cwd=project.directory, capture_output=True, text=True,
        timeout=PULL_TIMEOUT_SECONDS,
    )
    _log_result("pull", result)
    if result.returncode != 0:
        raise RuntimeError(f"pull failed with exit code {result.returncode}")


def recreate_containers(
    config: Config, project: Project, force: bool = False
) -> None:
    args = ["up", "-d", "--remove-orphans"]
    if force:
        args.append("--force-recreate")
    cmd = _compose_args(config, project, *args)
    log.info("[%s] recreating: %s", project.name, shlex.join(cmd))
    if config.dry_run:
        return
    result = subprocess.run(
        cmd, cwd=project.directory, capture_output=True, text=True,
        timeout=UP_TIMEOUT_SECONDS,
    )
    _log_result("up", result)
    if result.returncode != 0:
        raise RuntimeError(f"up failed with exit code {result.returncode}")


def snapshot_containers(
    project: Project, running: dict[str, str]
) -> dict[str, str]:
    """Container ids for this project's named containers."""
    return {n: i for n, i in running.items() if n in project.container_names}


def verify_running(config: Config, project: Project) -> list[str]:
    """Return this project's container names that are not running."""
    running = list_running_containers(config)
    return [n for n in project.container_names if n not in running]


# --------------------------------------------------------------------------
# Automatic rollback
# --------------------------------------------------------------------------


def rollback_ref_for(ref: str) -> str | None:
    """Return ``<image>:<tag>-ROLLBACK`` for a tag-based image reference.

    Returns ``None`` for digest-pinned and variable-tag references: a digest
    cannot drift on pull, and a ``${VAR}`` tag cannot be resolved without
    compose's environment, so neither gets a rollback tag.
    """
    if "@" in ref or "${" in ref:
        return None
    base, tag = split_image_ref(ref)
    return f"{base}:{tag}-ROLLBACK"


def image_exists(config: Config, ref: str) -> bool:
    """Return whether *ref* exists in the selected engine's image store."""
    result = subprocess.run(
        config.runtime.command("image", "inspect", ref, "--format", "{{.ID}}"),
        capture_output=True,
        text=True,
        timeout=60,
    )
    return result.returncode == 0


def tag_image(config: Config, source: str, target: str) -> None:
    result = subprocess.run(
        config.runtime.command("tag", source, target),
        capture_output=True,
        text=True,
        timeout=60,
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"{config.container_engine} tag {source} -> {target} failed: "
            f"{result.stderr.strip()}"
        )


def tag_rollback_targets(config: Config, project: Project) -> None:
    """Tag each local image referenced by the project as ``<image>-ROLLBACK``.

    Called before pulling so the previous version stays addressable by a
    stable, human-readable tag (and survives ``the engine's image prune command``).
    In dry-run mode the planned tags are only logged.
    """
    for ref in extract_image_refs(project.compose_file):
        rollback_ref = rollback_ref_for(ref)
        if rollback_ref is None:
            if "${" in ref:
                log.info(
                    "[%s] %s uses a variable tag; skipping rollback tag "
                    "(rollback unavailable for this project)",
                    project.name,
                    ref,
                )
            else:
                log.debug(
                    "[%s] %s is digest-pinned; no rollback tag needed",
                    project.name,
                    ref,
                )
            continue
        try:
            if not image_exists(config, ref):
                log.warning(
                    "[%s] image %s not present locally; no rollback tag created",
                    project.name,
                    ref,
                )
                continue
            if config.dry_run:
                log.info(
                    "[%s] would tag rollback image %s -> %s",
                    project.name,
                    ref,
                    rollback_ref,
                )
                continue
            tag_image(config, ref, rollback_ref)
            log.debug("[%s] tagged rollback image %s", project.name, rollback_ref)
        except (RuntimeError, subprocess.SubprocessError, OSError) as exc:
            log.warning(
                "[%s] could not tag rollback image for %s: %s", project.name, ref, exc
            )


def cleanup_rollback_tags(config: Config, project: Project) -> None:
    """Remove ``<image>-ROLLBACK`` tags after a verified successful update.

    Untagging lets the engine's image prune command reclaim the superseded
    image. Best effort: failures are logged but do not fail the update.
    """
    for ref in extract_image_refs(project.compose_file):
        rollback_ref = rollback_ref_for(ref)
        if rollback_ref is None:
            continue
        try:
            if not image_exists(config, rollback_ref):
                continue
            if config.dry_run:
                log.info(
                    "[%s] would remove rollback tag %s",
                    project.name,
                    rollback_ref,
                )
                continue
            result = subprocess.run(
                config.runtime.command("rmi", rollback_ref),
                capture_output=True,
                text=True,
                timeout=60,
            )
            if result.returncode != 0:
                log.warning(
                    "[%s] could not remove rollback tag %s: %s",
                    project.name,
                    rollback_ref,
                    result.stderr.strip(),
                )
                continue
            log.debug("[%s] removed rollback tag %s", project.name, rollback_ref)
        except (RuntimeError, subprocess.SubprocessError, OSError) as exc:
            log.warning(
                "[%s] could not remove rollback tag for %s: %s",
                project.name,
                ref,
                exc,
            )


def attempt_rollback(config: Config, project: Project) -> bool:
    """Restore the previous image tags and recreate the project. Best effort.

    Moving the original tag back onto the old image makes the untouched
    compose file resolve to the previous version on the next ``up -d``.
    """
    try:
        for ref in extract_image_refs(project.compose_file):
            rollback_ref = rollback_ref_for(ref)
            if rollback_ref is None:
                continue
            if not image_exists(config, rollback_ref):
                log.warning(
                    "[%s] no rollback image %s; leaving %s as-is",
                    project.name,
                    rollback_ref,
                    ref,
                )
                continue
            tag_image(config, rollback_ref, ref)
            log.warning("[%s] restored %s from %s", project.name, ref, rollback_ref)
        # Force: the tags were moved back, but a plain ``up -d`` would not
        # notice that running containers still use the new image.
        recreate_containers(config, project, force=True)
        return True
    except (RuntimeError, subprocess.SubprocessError, OSError) as exc:
        log.error("[%s] rollback failed: %s", project.name, exc)
        return False


def handle_failed_start(config: Config, project: Project, missing: list[str]) -> str:
    """Handle an update that left containers down. Returns the final status."""
    if not config.auto_rollback:
        log.error(
            "[%s] FAILED verification after update, not running: %s",
            project.name,
            ", ".join(missing),
        )
        return "failed"
    log.warning(
        "[%s] containers not running after update: %s; rolling back",
        project.name,
        ", ".join(missing),
    )
    if not attempt_rollback(config, project):
        return "failed"
    time.sleep(config.post_update_wait_seconds)
    still_missing = verify_running(config, project)
    if still_missing:
        log.error(
            "[%s] rollback did not restore containers: %s",
            project.name,
            ", ".join(still_missing),
        )
        return "failed"
    log.warning(
        "[%s] rolled back to previous image(s); update did not stick", project.name
    )
    return "rolled_back"


def update_project(config: Config, project: Project) -> str:
    """Update one project. Returns ``updated`` or ``unchanged``.

    Projects listed in ``no_pull_projects`` skip the pull step: their images
    are built locally and only change when rebuilt, in which case the drift
    check recreates the containers from the new image ID.
    """
    before = snapshot_containers(project, list_running_containers(config))
    if project.name in config.no_pull_projects:
        log.info("[%s] no_pull project; skipping pull", project.name)
    elif config.digest_check and images_are_current(
        config, project, extract_image_refs(project.compose_file)
    ):
        log.info("[%s] images already current; skipping pull", project.name)
    else:
        pull_images(config, project)
    force = containers_stale(config, project, list_running_containers(config))
    recreate_containers(config, project, force=force)
    if config.dry_run:
        return "updated"
    after = snapshot_containers(project, list_running_containers(config))
    return "updated" if after != before else "unchanged"


# --------------------------------------------------------------------------
# Logging setup and housekeeping
# --------------------------------------------------------------------------


def setup_logging(log_dir: Path, start: datetime, verbose: bool) -> Path:
    log_dir.mkdir(parents=True, exist_ok=True)
    log_file = log_dir / f"watchtower-next-{start.strftime('%Y%m%d-%H%M%S')}.log"

    file_handler = logging.FileHandler(log_file, encoding="utf-8")
    file_handler.setLevel(logging.DEBUG)
    file_handler.setFormatter(
        logging.Formatter("%(asctime)s %(levelname)-7s %(message)s")
    )

    stream_handler = logging.StreamHandler(sys.stdout)
    stream_handler.setLevel(logging.DEBUG if verbose else logging.INFO)
    stream_handler.setFormatter(logging.Formatter("%(message)s"))

    root = logging.getLogger()
    root.setLevel(logging.DEBUG)
    root.addHandler(file_handler)
    root.addHandler(stream_handler)
    return log_file


def prune_old_logs(log_dir: Path, retention_days: int) -> int:
    """Delete run logs older than the retention window. Returns removed count."""
    cutoff = datetime.now(timezone.utc) - timedelta(days=retention_days)
    removed = 0
    for log_file in log_dir.glob(LOG_FILE_GLOB):
        mtime = datetime.fromtimestamp(log_file.stat().st_mtime, tz=timezone.utc)
        if mtime < cutoff:
            log_file.unlink()
            removed += 1
    return removed


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Compose-file-based auto-updater for Podman or Docker projects."
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=Path(__file__).resolve().parent / DEFAULT_CONFIG_NAME,
        help=f"config file path (default: {DEFAULT_CONFIG_NAME} next to this script)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="print planned actions without executing them",
    )
    parser.add_argument(
        "--verbose", action="store_true", help="show command output on stdout"
    )
    return parser.parse_args(argv)


def check_compose_provider(config: Config) -> None:
    """Verify the compose command can locate a provider before touching anything.

    Podman Compose is only a dispatcher; without a Compose provider on the
    PATH every pull/up fails. Run the cheap read-only ``version`` subcommand
    first so a broken environment aborts the whole run instead of failing
    project by project.
    """
    cmd = [*_compose_command(config), "version"]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    except (subprocess.SubprocessError, OSError) as exc:
        raise RuntimeError(
            f"could not run {shlex.join(cmd)}: {exc}"
        ) from exc
    if result.returncode != 0:
        output = (result.stdout + result.stderr).strip()
        raise RuntimeError(
            f"{shlex.join(cmd)} failed with exit code {result.returncode}: {output} "
            "(is a Compose provider installed and on the PATH of the user "
            "running this script?)"
        )
    log.debug("compose provider check passed: %s", shlex.join(cmd))


def classify_projects(
    config: Config, projects: list[Project], running: dict[str, str]
) -> tuple[list[Project], RunStats]:
    """Split projects into updatable and non-updatable, logging the reasons."""
    stats = RunStats()
    updatable: list[Project] = []
    covered_names: set[str] = set()

    for project in projects:
        exclusion = match_exclusion(project, config)
        if exclusion is not None:
            stats.excluded += 1
            log.info("[%s] excluded (matched %r)", project.name, exclusion)
            continue
        running_here = [n for n in project.container_names if n in running]
        if not running_here:
            stats.skipped_unmatched += 1
            log.warning(
                "[%s] skipped: no running container matches container_name (%s)",
                project.name,
                ", ".join(project.container_names) or "none defined",
            )
            continue
        covered_names.update(project.container_names)
        log.info(
            "[%s] matched running containers: %s", project.name, ", ".join(running_here)
        )
        updatable.append(project)

    uncovered = sorted(set(running) - covered_names)
    if uncovered:
        log.info(
            "running containers not covered by any scanned project: %s",
            ", ".join(uncovered),
        )
    return updatable, stats


def run(config: Config, verbose: bool = False) -> int:
    start = datetime.now()
    log_file = setup_logging(config.log_dir, start, verbose=verbose)
    log.info("watchtower-next run started (log: %s)", log_file)
    if config.dry_run:
        log.info("dry-run mode: no changes will be made")

    if not config.dry_run:
        removed = prune_old_logs(config.log_dir, config.log_retention_days)
        if removed:
            log.info("pruned %d old log file(s)", removed)

    try:
        check_compose_provider(config)
    except (RuntimeError, subprocess.SubprocessError, OSError) as exc:
        log.error("compose provider check failed: %s", exc)
        return EXIT_SETUP_ERROR

    try:
        running = list_running_containers(config)
    except (RuntimeError, subprocess.SubprocessError, OSError) as exc:
        log.error("could not list running containers: %s", exc)
        return EXIT_SETUP_ERROR
    log.info("found %d running container(s)", len(running))

    projects = scan_projects(config)
    log.info(
        "scanned %d project(s) under %s", len(projects), config.base_dir
    )
    if not projects:
        log.warning("no compose files found; check base_dir and compose_file_regex")

    updatable, stats = classify_projects(config, projects, running)

    for project in updatable:
        try:
            if config.auto_rollback:
                tag_rollback_targets(config, project)
            status = update_project(config, project)
            if status == "updated" and not config.dry_run:
                time.sleep(config.post_update_wait_seconds)
                missing = verify_running(config, project)
                if missing:
                    status = handle_failed_start(config, project, missing)
                elif config.rollback_tag_cleanup:
                    cleanup_rollback_tags(config, project)
            if status in ("failed", "rolled_back"):
                if status == "failed":
                    stats.failed += 1
                else:
                    stats.rolled_back += 1
            else:
                setattr(stats, status, getattr(stats, status) + 1)
                log.info(
                    "[%s] %s%s",
                    project.name,
                    status,
                    ""
                    if config.dry_run
                    else f" (containers: {', '.join(project.container_names)})",
                )
        except (RuntimeError, subprocess.SubprocessError, OSError) as exc:
            log.error("[%s] FAILED: %s", project.name, exc)
            status = "failed"
            if config.auto_rollback and not config.dry_run:
                log.warning("[%s] attempting rollback after failure", project.name)
                if attempt_rollback(config, project):
                    status = "rolled_back"
                    log.warning(
                        "[%s] rolled back to previous image(s)", project.name
                    )
            if status == "rolled_back":
                stats.rolled_back += 1
            else:
                stats.failed += 1

    elapsed = datetime.now() - start
    log.info("run finished in %s: %s", elapsed, stats.summary())
    return EXIT_FAILURES if (stats.failed or stats.rolled_back) else EXIT_OK


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        config = load_config(args.config, dry_run=args.dry_run)
    except ConfigError as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return EXIT_SETUP_ERROR
    try:
        return run(config, verbose=args.verbose)
    except KeyboardInterrupt:
        print("interrupted", file=sys.stderr)
        return 130


if __name__ == "__main__":
    sys.exit(main())