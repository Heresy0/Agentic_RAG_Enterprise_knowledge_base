import json
import unittest
from contextlib import ExitStack, nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import call, patch

from deploy.tokyo import apply_release as release


REPOSITORY = "ghcr.io/heresy0/enterprise-knowledge-tokyo"
OLD_IMAGE = f"{REPOSITORY}@sha256:{'1' * 64}"
NEW_IMAGE = f"{REPOSITORY}@sha256:{'2' * 64}"
OLD_REVISION = "3" * 40
NEW_REVISION = "4" * 40
OLD_ID = f"sha256:{'5' * 64}"
NEW_ID = f"sha256:{'6' * 64}"
APPLICATIONS = ("knowledge", "erp", "mes")
DOCUMENT_PATH = "/app/data/documents"


class ReleaseInputTests(unittest.TestCase):
    def test_accepts_exact_digest_and_source_revision(self):
        payload = json.dumps({"image": NEW_IMAGE, "revision": NEW_REVISION}).encode()

        self.assertEqual(release.parse_release(payload), (NEW_IMAGE, NEW_REVISION))

    def test_rejects_missing_fields_wrong_registry_mutable_tags_and_invalid_hashes(self):
        invalid_payloads = (
            b"",
            b"{",
            b"{}",
            json.dumps({"image": f"{REPOSITORY}:latest", "revision": NEW_REVISION}).encode(),
            json.dumps({
                "image": NEW_IMAGE.replace("heresy0", "someone-else"),
                "revision": NEW_REVISION,
            }).encode(),
            json.dumps({"image": NEW_IMAGE, "revision": "main"}).encode(),
            json.dumps({"image": NEW_IMAGE, "revision": NEW_REVISION, "services": ["gateway"]}).encode(),
        )
        for payload in invalid_payloads:
            with self.subTest(payload=payload), self.assertRaises(release.DeploymentError):
                release.parse_release(payload)


class ComposeInvocationTests(unittest.TestCase):
    def test_apply_updates_only_the_three_apps_without_building_or_pulling(self):
        config = release.DeploymentConfig(Path(".").resolve(), "sopilot-fixture")

        with patch.object(release, "compose") as compose:
            release.apply_image(config, NEW_IMAGE)

        compose.assert_called_once()
        called_config, command, *arguments = compose.call_args.args
        self.assertEqual(called_config, config)
        self.assertEqual(command, "up")
        self.assertEqual(tuple(arguments[-3:]), APPLICATIONS)
        self.assertIn("--detach", arguments)
        self.assertIn("--no-deps", arguments)
        self.assertIn("--no-build", arguments)
        self.assertEqual(arguments[arguments.index("--pull") + 1], "never")
        self.assertEqual(compose.call_args.kwargs["image"], NEW_IMAGE)

    def test_compose_checks_that_the_override_resolves_to_the_approved_digest(self):
        config = release.DeploymentConfig(Path(".").resolve(), "sopilot-fixture")

        with patch.object(release, "compose", return_value=f"{NEW_IMAGE}\n" * 3) as compose:
            release.verify_compose_image(config, NEW_IMAGE, overridden=True)

        compose.assert_called_once_with(config, "config", "--images", *APPLICATIONS, image=NEW_IMAGE)

    def test_compose_rejects_a_service_with_a_different_digest(self):
        config = release.DeploymentConfig(Path(".").resolve(), "sopilot-fixture")

        with patch.object(release, "compose", return_value=f"{NEW_IMAGE}\n{OLD_IMAGE}\n"):
            with self.assertRaises(release.DeploymentError):
                release.verify_compose_image(config, NEW_IMAGE)


class TokyoDeploymentTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.project_dir = Path(stack.enter_context(TemporaryDirectory()))
        self.config = release.DeploymentConfig(self.project_dir, "sopilot-fixture")
        self.env_file = self.project_dir / "compose.env"
        self.env_contents = (
            b"# Keep unrelated settings byte-for-byte\n"
            + f"UNIFIED_IMAGE={OLD_IMAGE}\n".encode()
            + b"KEEP_SETTING=literal-value\n"
        )
        self.env_file.write_bytes(self.env_contents)
        (self.project_dir / "compose.yaml").write_text("services: {}\n", encoding="utf-8")
        self.running_image = OLD_IMAGE
        self.candidate_healthy = True
        self.candidate_revision = NEW_REVISION
        self.gateway = release.Container("gateway-original", "caddy:2", "gateway-image-id", ())
        self.compose_model = {
            "services": {
                service: {"volumes": [{
                    "type": "volume",
                    "source": f"{service}_documents",
                    "target": DOCUMENT_PATH,
                }]}
                for service in APPLICATIONS
            },
            "volumes": {
                f"{service}_documents": {"name": f"{service}-original-data", "external": True}
                for service in APPLICATIONS
            },
        }
        stack.enter_context(patch.object(release, "locked_project", return_value=nullcontext()))
        stack.enter_context(patch.object(release, "snapshot", side_effect=self.snapshot))
        stack.enter_context(patch.object(release, "check_ready", side_effect=self.check_ready))
        stack.enter_context(patch.object(release, "inspect_image", side_effect=self.inspect_image))
        self.verify_compose = stack.enter_context(patch.object(release, "verify_compose_image"))
        self.compose = stack.enter_context(patch.object(release, "compose", side_effect=self.render_compose))
        self.docker = stack.enter_context(patch.object(release, "docker", return_value=""))
        self.apply_image = stack.enter_context(
            patch.object(release, "apply_image", side_effect=self.switch_image)
        )

    def snapshot(self, config):
        image_id = NEW_ID if self.running_image == NEW_IMAGE else OLD_ID
        containers = {
            service: release.Container(
                f"{service}-{image_id[-1]}",
                self.running_image,
                image_id,
                (json.dumps({
                    "Type": "volume",
                    "Name": f"{service}-original-data",
                    "Destination": DOCUMENT_PATH,
                    "RW": True,
                }),),
            )
            for service in APPLICATIONS
        }
        containers["gateway"] = self.gateway
        return containers

    def render_compose(self, config, *arguments, image):
        self.assertEqual(config, self.config)
        self.assertEqual(arguments, ("config", "--format", "json", *APPLICATIONS))
        self.assertEqual(image, NEW_IMAGE)
        return json.dumps(self.compose_model)

    def inspect_image(self, image):
        if image == NEW_IMAGE:
            return NEW_ID, "linux/amd64", self.candidate_revision
        self.assertEqual(image, OLD_IMAGE)
        return OLD_ID, "linux/amd64", OLD_REVISION

    def check_ready(self):
        if self.running_image == NEW_IMAGE and not self.candidate_healthy:
            raise release.DeploymentError("candidate readiness failed")

    def switch_image(self, config, image):
        self.assertEqual(config, self.config)
        self.assertEqual(self.env_file.read_bytes(), self.env_contents)
        self.running_image = image

    def test_success_persists_only_the_approved_image_digest(self):
        self.assertTrue(release.deploy(self.config, NEW_IMAGE, NEW_REVISION))

        self.docker.assert_called_once()
        self.compose.assert_called_once()
        self.assertEqual(self.docker.call_args.args, ("image", "pull", "--platform", "linux/amd64", NEW_IMAGE))
        self.apply_image.assert_called_once_with(self.config, NEW_IMAGE)
        self.assertEqual(self.verify_compose.call_args_list, [
            call(self.config, OLD_IMAGE),
            call(self.config, NEW_IMAGE, overridden=True),
            call(self.config, NEW_IMAGE),
        ])
        self.assertEqual(
            self.env_file.read_bytes(),
            self.env_contents.replace(OLD_IMAGE.encode(), NEW_IMAGE.encode()),
        )

    def test_mismatched_image_source_label_never_recreates_services(self):
        self.candidate_revision = OLD_REVISION

        with self.assertRaises(release.DeploymentError):
            release.deploy(self.config, NEW_IMAGE, NEW_REVISION)

        self.apply_image.assert_not_called()
        self.assertEqual(self.running_image, OLD_IMAGE)
        self.assertEqual(self.env_file.read_bytes(), self.env_contents)

    def test_document_volume_drift_stops_before_recreating_services(self):
        self.compose_model["volumes"]["erp_documents"]["name"] = "an-unrelated-volume"

        with self.assertRaisesRegex(release.DeploymentError, "document volume for erp"):
            release.deploy(self.config, NEW_IMAGE, NEW_REVISION)

        self.apply_image.assert_not_called()
        self.assertEqual(self.running_image, OLD_IMAGE)
        self.assertEqual(self.env_file.read_bytes(), self.env_contents)

    def test_invalid_deployment_input_stops_before_any_docker_command(self):
        with self.assertRaises(release.DeploymentError):
            release.deploy(self.config, f"{REPOSITORY}:latest", NEW_REVISION)

        self.docker.assert_not_called()
        self.apply_image.assert_not_called()
        self.assertEqual(self.env_file.read_bytes(), self.env_contents)

    def test_ambiguous_existing_image_stops_before_any_docker_command(self):
        ambiguous_env = self.env_contents + f"UNIFIED_IMAGE={NEW_IMAGE}\n".encode()
        self.env_file.write_bytes(ambiguous_env)

        with self.assertRaises(release.DeploymentError):
            release.deploy(self.config, NEW_IMAGE, NEW_REVISION)

        self.docker.assert_not_called()
        self.apply_image.assert_not_called()
        self.assertEqual(self.env_file.read_bytes(), ambiguous_env)

    def test_readiness_failure_restores_the_previous_image(self):
        self.candidate_healthy = False

        with self.assertRaises(release.DeploymentError):
            release.deploy(self.config, NEW_IMAGE, NEW_REVISION)

        self.assertEqual(
            [call.args for call in self.apply_image.call_args_list],
            [(self.config, NEW_IMAGE), (self.config, OLD_IMAGE)],
        )
        self.assertEqual(self.running_image, OLD_IMAGE)
        self.assertEqual(self.env_file.read_bytes(), self.env_contents)

    def test_already_current_release_leaves_the_running_services_alone(self):
        self.assertFalse(release.deploy(self.config, OLD_IMAGE, OLD_REVISION))

        self.apply_image.assert_not_called()
        self.assertEqual(self.env_file.read_bytes(), self.env_contents)


if __name__ == "__main__":
    unittest.main()
