import json
import os
import shutil
import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory


ROOT = Path(__file__).resolve().parents[1]
REVISION = "1" * 40
API_DIGEST = "sha256:" + "a" * 64
VECTOR_DIGEST = "sha256:" + "b" * 64
REGISTRY_USER = "fixture-actor"
REGISTRY_TOKEN = "ghs_12345_header.payload-claim.signature"
SHIMS = """
    mktemp() { printf '%s\\n' "$TEST_CREDENTIALS_DIR"; }
    rm() { :; }
    rmdir() { :; }
    ssh-keygen() { [[ $1 == -F && $2 == case.invalid ]]; }
    gh() { printf '%s\\n' "$TEST_RELEASE_TIP"; }
    ssh() {
        local last=
        local expected_token=$TEST_REGISTRY_TOKEN
        unset TEST_REGISTRY_TOKEN
        for argument; do last="$argument"; done
        [[ " $* " == *" -o StrictHostKeyChecking=yes "* && "$last" == sopilot-tokyo-deploy ]]
        [[ " $* " != *"$expected_token"* ]]
        [[ $(export -p) != *"$expected_token"* ]]
        [[ -z ${TOKYO_DEPLOY_SSH_PRIVATE_KEY:-}${TOKYO_DEPLOY_SSH_KNOWN_HOSTS:-}${GH_TOKEN:-} ]]
        IFS= read -r payload
        printf '%s\\n' "$payload"
    }
    source deploy/tokyo/request_release.sh
"""


def find_shell():
    if os.name == "nt":
        git = shutil.which("git")
        if git:
            bundled = Path(git).parents[1] / "usr" / "bin" / "sh.exe"
            if bundled.is_file():
                return str(bundled)
    return shutil.which("bash")


class ReleaseRequestTests(unittest.TestCase):
    def run_request(self, **changes):
        shell = find_shell()
        if not shell:
            self.skipTest("Bash is not installed")
        with TemporaryDirectory() as credentials:
            environment = {
                **os.environ,
                "GITHUB_REF": "refs/heads/release/tokyo",
                "GITHUB_SHA": REVISION,
                "GITHUB_ACTOR": REGISTRY_USER,
                "GITHUB_REPOSITORY": "fixture/fixture",
                "GH_TOKEN": REGISTRY_TOKEN,
                "IMAGE_DIGEST": API_DIGEST,
                "VECTOR_IMAGE_DIGEST": VECTOR_DIGEST,
                "TOKYO_DEPLOY_SSH_HOST": "case.invalid",
                "TOKYO_DEPLOY_SSH_USER": "fixture-deploy",
                "TOKYO_DEPLOY_SSH_PRIVATE_KEY": "fixture-private-key",
                "TOKYO_DEPLOY_SSH_KNOWN_HOSTS": "fixture-known-hosts",
                "TEST_CREDENTIALS_DIR": Path(credentials).as_posix(),
                "TEST_RELEASE_TIP": REVISION,
                "TEST_REGISTRY_TOKEN": REGISTRY_TOKEN,
                **changes,
            }
            return subprocess.run(
                [shell, "-c", SHIMS], cwd=ROOT, env=environment,
                capture_output=True, text=True, timeout=15,
            )

    def test_exact_approved_image_refs_and_registry_token_reach_ssh_only_through_stdin(self):
        attempt = self.run_request()

        self.assertEqual(attempt.returncode, 0, attempt.stderr)
        self.assertNotIn(REGISTRY_TOKEN, attempt.stderr)
        self.assertEqual(json.loads(attempt.stdout), {
            "api_image": "ghcr.io/heresy0/enterprise-knowledge-tokyo@" + API_DIGEST,
            "vector_image": "ghcr.io/heresy0/sopilot-vector-sync-worker@" + VECTOR_DIGEST,
            "revision": REVISION,
            "registry_user": REGISTRY_USER,
            "registry_token": REGISTRY_TOKEN,
        })

    def test_valid_bot_actor_and_long_token_reach_ssh(self):
        actor = "a" * 65 + "[bot]"
        token = REGISTRY_TOKEN + "a" * (2048 - len(REGISTRY_TOKEN))
        attempt = self.run_request(GITHUB_ACTOR=actor, GH_TOKEN=token, TEST_REGISTRY_TOKEN=token)

        self.assertEqual(attempt.returncode, 0, attempt.stderr)
        self.assertEqual(json.loads(attempt.stdout)["registry_user"], actor)
        self.assertEqual(json.loads(attempt.stdout)["registry_token"], token)

    def test_invalid_registry_credentials_never_reach_ssh(self):
        for changes in ({"GH_TOKEN": ""}, {"GH_TOKEN": REGISTRY_TOKEN + '"'},
                        {"GH_TOKEN": REGISTRY_TOKEN + "\n"}, {"GH_TOKEN": "a" * 2049},
                        {"GITHUB_ACTOR": "bad:actor"}, {"GITHUB_ACTOR": "a" * 40}):
            with self.subTest(field=next(iter(changes))):
                attempt = self.run_request(**changes)
                self.assertNotEqual(attempt.returncode, 0)
                self.assertFalse(attempt.stdout)
                self.assertNotIn(REGISTRY_TOKEN, attempt.stderr)

    def test_incomplete_digest_pair_never_reaches_ssh(self):
        attempt = self.run_request(VECTOR_IMAGE_DIGEST="latest")

        self.assertNotEqual(attempt.returncode, 0)
        self.assertFalse(attempt.stdout)
        self.assertIn("digest is invalid", attempt.stderr)

    def test_stale_approved_revision_never_reaches_ssh(self):
        attempt = self.run_request(TEST_RELEASE_TIP="2" * 40)

        self.assertNotEqual(attempt.returncode, 0)
        self.assertFalse(attempt.stdout)
        self.assertIn("Review that candidate instead", attempt.stderr)


if __name__ == "__main__":
    unittest.main()
