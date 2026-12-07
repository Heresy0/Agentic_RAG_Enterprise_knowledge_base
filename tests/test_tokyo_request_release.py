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
SHIMS = """
    mktemp() { printf '%s\\n' "$TEST_CREDENTIALS_DIR"; }
    rm() { :; }
    rmdir() { :; }
    ssh-keygen() { [[ $1 == -F && $2 == case.invalid ]]; }
    gh() { printf '%s\\n' "$TEST_RELEASE_TIP"; }
    ssh() {
        local last=
        for argument; do last="$argument"; done
        [[ " $* " == *" -o StrictHostKeyChecking=yes "* && "$last" == sopilot-tokyo-deploy ]]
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
                "GITHUB_REPOSITORY": "fixture/fixture",
                "GH_TOKEN": "fixture-token",
                "IMAGE_DIGEST": API_DIGEST,
                "VECTOR_IMAGE_DIGEST": VECTOR_DIGEST,
                "TOKYO_DEPLOY_SSH_HOST": "case.invalid",
                "TOKYO_DEPLOY_SSH_USER": "fixture-deploy",
                "TOKYO_DEPLOY_SSH_PRIVATE_KEY": "fixture-private-key",
                "TOKYO_DEPLOY_SSH_KNOWN_HOSTS": "fixture-known-hosts",
                "TEST_CREDENTIALS_DIR": Path(credentials).as_posix(),
                "TEST_RELEASE_TIP": REVISION,
                **changes,
            }
            return subprocess.run(
                [shell, "-c", SHIMS], cwd=ROOT, env=environment,
                capture_output=True, text=True, timeout=15,
            )

    def test_only_exact_approved_image_refs_and_revision_reach_ssh(self):
        attempt = self.run_request()

        self.assertEqual(attempt.returncode, 0, attempt.stderr)
        self.assertEqual(json.loads(attempt.stdout), {
            "api_image": "ghcr.io/heresy0/enterprise-knowledge-tokyo@" + API_DIGEST,
            "vector_image": "ghcr.io/heresy0/sopilot-vector-sync-worker@" + VECTOR_DIGEST,
            "revision": REVISION,
        })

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
