import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import watchtower_next as wt


class WatchtowerNextTests(unittest.TestCase):
    def make_config(self, engine=None, extra=""):
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        root = Path(temp_dir.name)
        base_dir = root / "containers"
        base_dir.mkdir()
        lines = [f"base_dir = {json.dumps(str(base_dir))}"]
        if engine is not None:
            lines.append(f"container_engine = {json.dumps(engine)}")
        if extra:
            lines.append(extra)
        config_file = root / "config.toml"
        config_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return wt.load_config(config_file, dry_run=False)

    @staticmethod
    def completed(stdout="", stderr="", returncode=0):
        return subprocess.CompletedProcess(
            args=[], returncode=returncode, stdout=stdout, stderr=stderr
        )

    def test_defaults_to_podman(self):
        config = self.make_config()

        self.assertEqual(config.container_engine, "podman")
        self.assertEqual(config.compose_command, ("podman", "compose"))
        self.assertFalse(config.ignore_buildable)

    def test_docker_config_derives_compose_and_host_commands(self):
        host = "unix:///Users/jorge/.colima/default/docker.sock"
        config = self.make_config(
            "docker", f"docker_host = {json.dumps(host)}"
        )

        self.assertEqual(config.compose_command, ("docker", "compose"))
        self.assertTrue(config.ignore_buildable)
        self.assertEqual(
            config.runtime.command("ps"),
            ["docker", "--host", host, "ps"],
        )
        self.assertEqual(
            wt._compose_command(config),
            ["docker", "--host", host, "compose"],
        )

    def test_rejects_unknown_engine(self):
        with self.assertRaises(wt.ConfigError):
            self.make_config("containerd")

    def test_list_running_containers_uses_selected_runtime(self):
        host = "unix:///tmp/docker.sock"
        config = self.make_config("docker", f"docker_host = {json.dumps(host)}")
        result = self.completed(stdout="web\tabc123\n")

        with patch.object(wt.subprocess, "run", return_value=result) as run:
            containers = wt.list_running_containers(config)

        self.assertEqual(containers, {"web": "abc123"})
        self.assertEqual(
            run.call_args.args[0],
            ["docker", "--host", host, "ps", "--format", "{{.Names}}\t{{.ID}}"],
        )

    def test_image_exists_uses_inspect_instead_of_podman_only_command(self):
        config = self.make_config("docker")

        with patch.object(
            wt.subprocess, "run", return_value=self.completed()
        ) as run:
            self.assertTrue(wt.image_exists(config, "example/app:latest"))

        command = run.call_args.args[0]
        self.assertEqual(
            command[:4], ["docker", "image", "inspect", "example/app:latest"]
        )
        self.assertNotIn("exists", command)

    def test_docker_digest_check_safely_falls_back_to_pull(self):
        config = self.make_config("docker")

        with patch.object(wt.subprocess, "run") as run:
            digests = wt.remote_image_digests(config, "example/app:latest")

        self.assertEqual(digests, set())
        run.assert_not_called()

    def test_current_images_accepts_matching_digest(self):
        config = self.make_config()
        project = wt.Project(name="web", compose_file=Path("compose.yaml"))

        with (
            patch.object(
                wt, "remote_image_digests", return_value={"sha256:old", "sha256:new"}
            ),
            patch.object(
                wt, "local_image_digests", return_value={"sha256:new"}
            ),
        ):
            self.assertTrue(
                wt.images_are_current(config, project, ["example/app:latest"])
            )

    def test_docker_pull_ignores_buildable_images(self):
        host = "unix:///tmp/docker.sock"
        config = self.make_config("docker", f"docker_host = {json.dumps(host)}")
        project = wt.Project(name="web", compose_file=Path("compose.yaml"))

        with patch.object(
            wt.subprocess, "run", return_value=self.completed()
        ) as run:
            wt.pull_images(config, project)

        self.assertEqual(
            run.call_args.args[0],
            [
                "docker",
                "--host",
                host,
                "compose",
                "-f",
                "compose.yaml",
                "pull",
                "--ignore-buildable",
            ],
        )

    def test_podman_pull_command_is_unchanged(self):
        config = self.make_config()
        project = wt.Project(name="web", compose_file=Path("compose.yaml"))

        with patch.object(
            wt.subprocess, "run", return_value=self.completed()
        ) as run:
            wt.pull_images(config, project)

        self.assertEqual(
            run.call_args.args[0],
            ["podman", "compose", "-f", "compose.yaml", "pull"],
        )


if __name__ == "__main__":
    unittest.main()
