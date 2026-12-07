import importlib.util
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import DEFAULT, call, patch


DIRECTORY = Path(__file__).resolve().parent
HELPER = DIRECTORY.parent / "deploy" / "tokyo" / "apply_release.py"
SPEC = importlib.util.spec_from_file_location("tokyo_apply_release", HELPER)
release_helper = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = release_helper
SPEC.loader.exec_module(release_helper)


API_REPOSITORY = "ghcr.io/heresy0/enterprise-knowledge-tokyo"
VECTOR_REPOSITORY = "ghcr.io/heresy0/sopilot-vector-sync-worker"
API_IMAGE = f"{API_REPOSITORY}@sha256:{'a' * 64}"
VECTOR_IMAGE = f"{VECTOR_REPOSITORY}@sha256:{'b' * 64}"
REVISION = "c" * 40
OLD_API_IMAGE = f"sha256:{'d' * 64}"
OLD_VECTOR_IMAGE = f"sha256:{'e' * 64}"
REQUEST = {"api_image": API_IMAGE, "vector_image": VECTOR_IMAGE, "revision": REVISION}
METRIC = 'enterprise_vector_sync_worker_last_successful_poll_timestamp_seconds{route="%s"} %s\n'


def encoded(value):
    return json.dumps(value).encode("utf-8")


def metric(route, value):
    return (METRIC % (route, value)).encode("ascii")


def api_document():
    return {
        "name": "tokyo-single-api",
        "services": {
            "unified": {"image": OLD_API_IMAGE, "pull_policy": "never", "read_only": True},
            "document-list-cache": {"image": "redis:7-alpine"},
        },
        "networks": {"database": {"external": True}},
        "volumes": {"documents": {"external": True}},
    }


def worker_env():
    return (
        "# Preserve the image references and unrelated settings exactly.\n"
        f"TOKYO_INDEX_IMAGE={OLD_API_IMAGE}\n"
        "TOKYO_INDEX_WORKER_ID=stable-routed-worker\n"
        f"TOKYO_VECTOR_IMAGE={OLD_VECTOR_IMAGE}\n"
        "TOKYO_KNOWLEDGE_DOCUMENTS=tokens_$with_literal_dollar=allowed\n"
    ).encode("utf-8")


class RequestTests(unittest.TestCase):
    def test_accepts_the_approved_immutable_references(self):
        release = release_helper.parse_release(encoded(REQUEST) + b"\n")
        self.assertEqual((release.api_image, release.vector_image, release.revision), tuple(REQUEST.values()))

    def test_rejects_invalid_or_out_of_scope_references(self):
        for field, invalid in (
            ("api_image", f"{API_REPOSITORY}:latest"),
            ("api_image", f"{API_REPOSITORY}@sha256:{'a' * 63}"),
            ("api_image", f"{API_REPOSITORY}@sha256:{'A' * 64}"),
            ("api_image", API_IMAGE + "\n"),
            ("api_image", VECTOR_IMAGE),
            ("api_image", API_IMAGE.replace("/heresy0/", "/elsewhere/")),
            ("vector_image", f"{VECTOR_REPOSITORY}:latest"),
            ("vector_image", API_IMAGE),
            ("vector_image", VECTOR_IMAGE.replace("ghcr.io/", "docker.io/")),
            ("vector_image", f"{VECTOR_REPOSITORY}@sha512:{'b' * 128}"),
            ("revision", "c" * 39),
            ("revision", "g" * 40),
            ("revision", None),
        ):
            with self.subTest(field=field, invalid=invalid):
                with self.assertRaises((ValueError, RuntimeError)):
                    release_helper.parse_release(encoded({**REQUEST, field: invalid}))

    def test_rejects_extra_missing_duplicate_and_invalid_json(self):
        duplicate = b'{"revision":"' + b"d" * 40 + b'",' + encoded(REQUEST)[1:]
        payloads = {
            "extra key": encoded({**REQUEST, "service": "gateway"}),
            "missing key": encoded({"api_image": API_IMAGE, "revision": REVISION}),
            "duplicate key": duplicate,
            "non-object": encoded([REQUEST]),
            "invalid JSON": b"{",
            "non-UTF-8": b"\xff",
            "trailing data": encoded(REQUEST) + b"{}",
        }
        for name, payload in payloads.items():
            with self.subTest(payload=name):
                with self.assertRaises((ValueError, RuntimeError)):
                    release_helper.parse_release(payload)


class ManifestTests(unittest.TestCase):
    def test_updates_the_unified_api_only(self):
        expected = api_document()
        raw = json.dumps(expected, indent=2).encode() + b"\n"
        changed, previous = release_helper.replace_api_image(raw, API_IMAGE)
        self.assertEqual(previous, OLD_API_IMAGE)
        expected["services"]["unified"]["image"] = API_IMAGE
        self.assertEqual(json.loads(changed), expected)

    def test_requires_the_unified_service_and_its_existing_image(self):
        for services in ({"document-list-cache": {"image": "redis:7-alpine"}}, {"unified": {}}):
            with self.subTest(services=services):
                with self.assertRaises((ValueError, RuntimeError)):
                    release_helper.replace_api_image(encoded({**api_document(), "services": services}), API_IMAGE)

    def test_updates_only_the_two_worker_image_lines(self):
        raw = worker_env()
        changed, previous = release_helper.replace_worker_images(raw, API_IMAGE, VECTOR_IMAGE)
        expected = raw.replace(OLD_API_IMAGE.encode(), API_IMAGE.encode()).replace(
            OLD_VECTOR_IMAGE.encode(), VECTOR_IMAGE.encode()
        )
        self.assertEqual(changed, expected)
        self.assertEqual(set(previous.values()), {OLD_API_IMAGE, OLD_VECTOR_IMAGE})

    def test_rejects_missing_and_duplicate_worker_image_lines(self):
        raw = worker_env()
        for modified in (
            b"\n".join(line for line in raw.split(b"\n") if not line.startswith(b"TOKYO_VECTOR_IMAGE=")),
            raw + f"TOKYO_INDEX_IMAGE={OLD_API_IMAGE}\n".encode(),
        ):
            with self.subTest(modified=modified):
                with self.assertRaises((ValueError, RuntimeError)):
                    release_helper.replace_worker_images(modified, API_IMAGE, VECTOR_IMAGE)


class VectorReadinessTests(unittest.TestCase):
    def test_enabled_routes_use_the_runtime_flags(self):
        raw = encoded({"routes": [
            {"name": "knowledge", "index_enabled": True},
            {"name": "erp", "index_enabled": False},
            {"name": "mes"},
        ]})
        self.assertEqual(release_helper.enabled_routes(raw), {"knowledge", "mes"})

    def test_accepts_exact_enabled_routes_whose_polls_follow_startup(self):
        sample = metric("knowledge", "1.700000019e+09") + metric("mes", "1700000010.25")
        self.assertTrue(release_helper.fresh_vector_routes(sample, {"knowledge", "mes"}, 1700000010.25, 1700000020))

    def test_rejects_stale_missing_duplicate_and_unexpected_samples(self):
        knowledge = metric("knowledge", 1700000019)
        mes = metric("mes", 1700000019)
        for name, sample in {
            "pre-start same second": knowledge + metric("mes", "1700000010.10"),
            "missing": knowledge,
            "duplicate": knowledge + knowledge + mes,
            "unexpected": knowledge + mes + metric("erp", 1700000019),
            "too far in the future": knowledge + metric("mes", 1700000023),
            "invalid number": knowledge + metric("mes", "NaN"),
            "infinite": knowledge + metric("mes", "+Inf"),
        }.items():
            with self.subTest(name=name):
                self.assertFalse(
                    release_helper.fresh_vector_routes(sample, {"knowledge", "mes"}, 1700000010.25, 1700000020)
                )


class GatewayTests(unittest.TestCase):
    def test_checks_three_existing_readiness_and_ui_metadata_prefixes(self):
        statuses = {key: "up" for key in ("database", "redis", "milvus")}
        responses = {}
        expected = []
        for prefix in ("", "/erp", "/mes"):
            for endpoint, value in (("/health/ready", statuses), ("/ui/config", {"base_path": prefix})):
                address = f"http://127.0.0.1:8000{prefix}{endpoint}"
                response = io.BytesIO(encoded(value))
                response.status = 200
                responses[address] = response
                expected.append(call(address, timeout=6))
        with patch.object(release_helper, "build_opener") as opener:
            opener.return_value.open.side_effect = lambda address, timeout: responses[address]
            fingerprints = release_helper.gateway_ready()
        self.assertEqual(opener.return_value.open.call_args_list, expected)
        self.assertEqual(len(set(fingerprints)), 3)

    def test_stops_if_a_workspace_dependency_is_down(self):
        ready = io.BytesIO(encoded({"database": "up", "redis": "down", "milvus": "up"}))
        ready.status = 200
        with patch.object(release_helper, "build_opener") as opener:
            opener.return_value.open.return_value = ready
            with self.assertRaisesRegex(RuntimeError, "not ready"):
                release_helper.gateway_ready()
        opener.return_value.open.assert_called_once_with("http://127.0.0.1:8000/health/ready", timeout=6)


class RolloutTests(unittest.TestCase):
    def setUp(self):
        temporary = self.enterContext(tempfile.TemporaryDirectory(dir=DIRECTORY))
        api_dir, worker_dir = Path(temporary) / "api", Path(temporary) / "workers"
        api_dir.mkdir()
        worker_dir.mkdir()
        self.config = release_helper.Config(
            api_dir,
            api_dir / "compose.json",
            worker_dir,
            worker_dir / "compose.yml",
            worker_dir / "compose.env",
            worker_dir / "mounts.json",
            worker_dir / "routes.json",
        )
        self.raw_api = json.dumps(api_document(), indent=4).replace("\n", "\r\n").encode() + b"\r\n"
        self.raw_workers = worker_env().replace(b"\n", b"\r\n")
        self.routes_raw = encoded({"routes": [{"name": "knowledge", "index_enabled": True}]})
        self.config.api_compose_file.write_bytes(self.raw_api)
        self.config.worker_env_file.write_bytes(self.raw_workers)
        self.config.worker_routes_file.write_bytes(self.routes_raw)
        self.release = release_helper.parse_release(encoded(REQUEST))

    def add_simulated_runtime(self):
        runtime = self.enterContext(patch.multiple(
            release_helper,
            atomic_replace=DEFAULT,
            compose=DEFAULT,
            ensure_workers_stopped=DEFAULT,
            execute=DEFAULT,
            gateway_ready=DEFAULT,
            image_id=DEFAULT,
            operating_state=DEFAULT,
            preserve_rendered=DEFAULT,
            rendered=DEFAULT,
            snapshot=DEFAULT,
            verify_runtime=DEFAULT,
            verify_vector=DEFAULT,
        ))
        self.enterContext(patch.object(release_helper, "backup_config", create=True))
        self.enterContext(patch.object(release_helper.signal, "SIGHUP", 1, create=True))
        self.enterContext(patch.object(release_helper.signal, "signal"))

        def replace(path, expected, replacement):
            self.assertIn(path, {self.config.api_compose_file, self.config.worker_env_file})
            self.assertEqual(path.read_bytes(), expected)
            path.write_bytes(replacement)

        runtime["atomic_replace"].side_effect = replace
        runtime["snapshot"].return_value = {
            name: {"Id": f"previous-{name}"}
            for name in (
                "tokyo-single-api-unified-1", "tokyo-routed-workers-index-1", "tokyo-routed-workers-vector-sync-1"
            )
        }
        runtime["image_id"].side_effect = lambda reference, revision=None: reference
        return runtime

    def assert_service_updates(self, compose, repetitions):
        services = [(entry.args[1], entry.args[-1]) for entry in compose.call_args_list]
        self.assertEqual(services, [
            ("tokyo-single-api", "unified"),
            ("tokyo-routed-workers", "index"),
            ("tokyo-routed-workers", "vector-sync"),
        ] * repetitions)
        for entry in compose.call_args_list:
            self.assertIn("--no-deps", entry.args)
            self.assertIn("--no-build", entry.args)

    def test_rollout_recreates_only_unified_api_and_the_two_routed_workers(self):
        runtime = self.add_simulated_runtime()
        self.assertTrue(release_helper.deploy(self.config, self.release))
        self.assert_service_updates(runtime["compose"], 1)
        runtime["ensure_workers_stopped"].assert_called_once_with(self.config)
        self.assertEqual(runtime["execute"].call_args_list, [
            call("docker", "image", "pull", API_IMAGE, timeout=150),
            call("docker", "image", "pull", VECTOR_IMAGE, timeout=150),
        ])
        self.assertEqual(json.loads(self.config.api_compose_file.read_bytes())["services"]["unified"]["image"], API_IMAGE)
        self.assertIn(f"TOKYO_VECTOR_IMAGE={VECTOR_IMAGE}".encode(), self.config.worker_env_file.read_bytes())
        self.assertEqual(self.config.worker_routes_file.read_bytes(), self.routes_raw)

    def test_rollout_restores_original_json_and_env_bytes_after_stale_go_metrics(self):
        runtime = self.add_simulated_runtime()
        runtime["verify_vector"].side_effect = [RuntimeError("stale metrics"), None]
        with self.assertRaisesRegex(RuntimeError, "original image references, files and runtime checks were restored"):
            release_helper.deploy(self.config, self.release)
        self.assertEqual(self.config.api_compose_file.read_bytes(), self.raw_api)
        self.assertEqual(self.config.worker_env_file.read_bytes(), self.raw_workers)
        self.assertEqual(self.config.worker_routes_file.read_bytes(), self.routes_raw)
        self.assert_service_updates(runtime["compose"], 2)
        self.assertEqual(runtime["ensure_workers_stopped"].call_args_list, [call(self.config)] * 2)
        self.assertEqual([entry.args[0] for entry in runtime["verify_vector"].call_args_list], [{"knowledge"}] * 2)

    def test_restores_a_partial_config_update_before_api_recreation(self):
        runtime = self.add_simulated_runtime()
        replace = runtime["atomic_replace"].side_effect

        def fail_new_worker_env(path, expected, replacement):
            if path == self.config.worker_env_file and replacement != self.raw_workers:
                raise OSError("simulated write failure")
            replace(path, expected, replacement)

        runtime["atomic_replace"].side_effect = fail_new_worker_env
        with self.assertRaisesRegex(RuntimeError, "original image references, files and runtime checks were restored"):
            release_helper.deploy(self.config, self.release)
        self.assertEqual(self.config.api_compose_file.read_bytes(), self.raw_api)
        self.assertEqual(self.config.worker_env_file.read_bytes(), self.raw_workers)
        self.assertEqual([(entry.args[1], entry.args[-1]) for entry in runtime["compose"].call_args_list], [
            ("tokyo-routed-workers", "index"),
            ("tokyo-routed-workers", "vector-sync"),
        ])

    def test_stops_the_go_worker_and_index_worker_in_order(self):
        vector, index = "tokyo-routed-workers-vector-sync-1", "tokyo-routed-workers-index-1"
        fixtures = {
            name: {"Config": {"Labels": {"com.docker.compose.project": "tokyo-routed-workers",
                                           "com.docker.compose.service": service}}}
            for name, service in ((vector, "vector-sync"), (index, "index"))
        }
        original = f"{vector}\n{index}\ntokyo-single-api-unified-1\n".encode()
        with patch.object(release_helper, "execute", side_effect=[original, b"tokyo-single-api-unified-1\n"]), \
             patch.object(release_helper, "inspect", side_effect=lambda name: {name: fixtures[name]}), \
             patch.object(release_helper, "compose") as compose:
            release_helper.ensure_workers_stopped(self.config)
        self.assertEqual(compose.call_args_list, [
            call(self.config, "tokyo-routed-workers", "stop", "--timeout", "60", "vector-sync", timeout=75),
            call(self.config, "tokyo-routed-workers", "stop", "--timeout", "60", "index", timeout=75),
        ])


if __name__ == "__main__":
    unittest.main(verbosity=2)
