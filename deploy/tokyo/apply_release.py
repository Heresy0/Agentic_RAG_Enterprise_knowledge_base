#!/usr/bin/python3
"""Apply an approved application image to Tokyo's existing Compose project."""

import json
import os
import re
import signal
import stat
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from http.client import HTTPConnection, HTTPException
from pathlib import Path


CONFIG_PATH = Path("/etc/sopilot-tokyo-deploy.json")
APPLICATIONS = ("knowledge", "erp", "mes")
SERVICE_NAMES = (*APPLICATIONS, "gateway")
READINESS_PATHS = ("/health/ready", "/erp/health/ready", "/mes/health/ready")
DOCUMENT_PATH = "/app/data/documents"
REPOSITORY = "ghcr.io/heresy0/enterprise-knowledge-tokyo"
IMAGE_ID = re.compile(r"sha256:[a-f0-9]{64}")
IMAGE_REFERENCE = re.compile(re.escape(REPOSITORY) + r"@sha256:[a-f0-9]{64}")
REVISION = re.compile(r"[a-f0-9]{40}")
IMAGE_SETTING = re.compile(rb"(?m)^UNIFIED_IMAGE=([^\r\n]*)\r?$")
DOCKER_ENV = {"HOME": "/root", "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"}
INTERRUPT_SIGNALS = (signal.SIGINT, signal.SIGTERM, getattr(signal, "SIGHUP", signal.SIGTERM))


class DeploymentError(RuntimeError):
    """A failure whose message is safe to display in the release job."""


@dataclass(frozen=True)
class DeploymentConfig:
    project_dir: Path
    project_name: str

    @property
    def compose_file(self):
        return self.project_dir / "compose.yaml"

    @property
    def env_file(self):
        return self.project_dir / "compose.env"


@dataclass(frozen=True)
class Container:
    container_id: str
    image: str
    image_id: str
    mounts: tuple


def json_object(payload):
    def unique_fields(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                raise ValueError("Duplicate JSON key")
            result[key] = value
        return result

    return json.loads(payload, object_pairs_hook=unique_fields)


def parse_release(payload):
    try:
        fields = json_object(payload) if len(payload) <= 1024 else None
        if not isinstance(fields, dict) or fields.keys() != {"image", "revision"}:
            raise ValueError
        image, revision = fields["image"], fields["revision"]
        if not IMAGE_REFERENCE.fullmatch(image) or not REVISION.fullmatch(revision):
            raise ValueError
    except (ValueError, TypeError, RecursionError):
        raise DeploymentError("Expected an immutable Tokyo image and its 40-character revision") from None
    return image, revision


def validate_path(path, expected_type):
    info = path.lstat()
    if not expected_type(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
        raise DeploymentError("Deployment paths must be root-owned and not writable by group or others")


def load_config(path=CONFIG_PATH):
    validate_path(path, stat.S_ISREG)
    try:
        fields = json_object(path.read_bytes())
        if not isinstance(fields, dict) or fields.keys() != {"project_dir", "project_name"}:
            raise ValueError
        project_dir = Path(fields["project_dir"])
        name = fields["project_name"]
        if not project_dir.is_absolute() or not re.fullmatch(r"[a-z0-9][a-z0-9_-]*", name):
            raise ValueError
    except (ValueError, TypeError, RecursionError):
        raise DeploymentError("Invalid Tokyo deployment configuration") from None
    for directory in (*reversed(project_dir.parents), project_dir):
        validate_path(directory, stat.S_ISDIR)
    config = DeploymentConfig(project_dir, name)
    for file in (config.compose_file, config.env_file):
        validate_path(file, stat.S_ISREG)
    return config


@contextmanager
def locked_project(config):
    import fcntl

    lock_path = config.project_dir / ".sopilot-release.lock"
    descriptor = os.open(lock_path, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise DeploymentError("Another Tokyo release holds the deployment lock") from None
        yield
    finally:
        os.close(descriptor)


def docker(*args, timeout=25, environment=None):
    try:
        completed = subprocess.run(
            ["/usr/bin/docker", "--host", "unix:///var/run/docker.sock", *args],
            check=True,
            timeout=timeout,
            env=DOCKER_ENV if environment is None else environment,
            capture_output=True,
            text=True,
        )
    except subprocess.TimeoutExpired:
        raise DeploymentError("Docker command timed out") from None
    except (OSError, subprocess.CalledProcessError):
        raise DeploymentError("Docker command failed") from None
    return completed.stdout.strip()


def compose(config, *args, image=None, timeout=25):
    environment = DOCKER_ENV.copy()
    if image is not None:
        environment["UNIFIED_IMAGE"] = image
    return docker(
        "compose", "--project-directory", str(config.project_dir), "--project-name", config.project_name,
        "--env-file", str(config.env_file), "-f", str(config.compose_file), *args,
        timeout=timeout, environment=environment,
    )


def snapshot(config):
    inspect_fields = "\n".join((
        "{{json .Config.Image}}", "{{json .Image}}", "{{json .State.Status}}",
        "{{if .State.Health}}{{json .State.Health.Status}}{{else}}null{{end}}", "{{json .Mounts}}",
        '{{json (index .Config.Labels "com.docker.compose.project")}}',
        '{{json (index .Config.Labels "com.docker.compose.service")}}',
        '{{json (index .Config.Labels "com.docker.compose.project.working_dir")}}',
        '{{json (index .Config.Labels "com.docker.compose.project.config_files")}}',
    ))
    result = {}
    for service in SERVICE_NAMES:
        container_id = compose(config, "ps", "--all", "--quiet", service)
        if not re.fullmatch(r"[a-f0-9]{12,64}", container_id):
            raise DeploymentError(f"Expected exactly one existing container for {service}")
        output = docker("container", "inspect", "--format", inspect_fields, container_id)
        image, image_id, state, health, mounts, project, label, directory, files = map(json.loads, output.splitlines())
        if (project, label, directory, files) != (
            config.project_name, service, str(config.project_dir), str(config.compose_file)
        ):
            raise DeploymentError(f"Compose identity differs for {service}")
        if state != "running" or (service in APPLICATIONS and health != "healthy"):
            raise DeploymentError(f"Container is not ready for {service}")
        if service in APPLICATIONS and not any(
            mount["Type"] == "volume" and mount["Destination"] == DOCUMENT_PATH and mount.get("Name")
            for mount in mounts
        ):
            raise DeploymentError(f"Expected the existing document volume for {service}")
        mount_state = tuple(sorted(json.dumps(mount, sort_keys=True) for mount in mounts))
        result[service] = Container(container_id, image, image_id, mount_state)
    return result


def inspect_image(image):
    output = docker(
        "image", "inspect", "--format",
        '{{.Id}} {{.Os}}/{{.Architecture}} {{index .Config.Labels "org.opencontainers.image.revision"}}', image,
    ).split()
    if len(output) != 3 or not IMAGE_ID.fullmatch(output[0]):
        raise DeploymentError("Could not verify the local image metadata")
    return tuple(output)


def check_ready():
    for path in READINESS_PATHS:
        connection = HTTPConnection("127.0.0.1", 8000, timeout=8)
        try:
            connection.request("GET", path)
            response = connection.getresponse()
            payload = json.loads(response.read(8192))
            if response.status != 200 or not isinstance(payload, dict) or payload.get("status") != "ok" or any(
                payload.get(key) != "up" for key in ("database", "redis", "milvus")
            ):
                raise DeploymentError(f"Tokyo readiness check failed for {path}")
        except (OSError, HTTPException, ValueError):
            raise DeploymentError(f"Tokyo readiness check failed for {path}") from None
        finally:
            connection.close()


def apply_image(config, image):
    compose(
        config, "up", "--detach", "--no-deps", "--no-build", "--pull", "never", "--wait", "--wait-timeout", "180",
        *APPLICATIONS,
        image=image,
        timeout=210,
    )


def verify_compose_image(config, image, *, overridden=False):
    output = compose(config, "config", "--images", *APPLICATIONS, image=image if overridden else None)
    if set(output.splitlines()) != {image}:
        raise DeploymentError("The Compose application images do not resolve to the expected digest")


def verify_document_volumes(config, baseline, image):
    try:
        model = json.loads(compose(config, "config", "--format", "json", *APPLICATIONS, image=image))
        for service in APPLICATIONS:
            planned, = (mount for mount in model["services"][service]["volumes"] if mount["target"] == DOCUMENT_PATH)
            mounted, = (mount for mount in map(json.loads, baseline[service].mounts) if mount["Destination"] == DOCUMENT_PATH)
            volume = model["volumes"][planned["source"]]
            planned_writable = not planned.get("read_only", False)
            if (
                planned["type"] != "volume" or mounted["Type"] != "volume" or volume.get("external") is not True
                or volume["name"] != mounted["Name"] or planned_writable != mounted["RW"]
            ):
                raise DeploymentError(f"Compose would change the existing document volume for {service}")
    except (KeyError, TypeError, ValueError, AttributeError):
        raise DeploymentError("Could not match the planned document volumes to their running external volumes") from None


def verify_runtime(config, baseline, image, image_id):
    current = snapshot(config)
    if current["gateway"] != baseline["gateway"]:
        raise DeploymentError("The existing Tokyo gateway changed during the release")
    for service in APPLICATIONS:
        app = current[service]
        if (app.image, app.image_id, app.mounts) != (image, image_id, baseline[service].mounts):
            raise DeploymentError(f"Image or existing mounts do not match for {service}")
    check_ready()


def atomic_replace(path, expected, replacement):
    metadata = path.stat()
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".sopilot-compose-", delete=False) as draft:
        temporary = Path(draft.name)
        try:
            draft.write(replacement)
            draft.flush()
            if hasattr(os, "fchown"):
                os.fchown(draft.fileno(), metadata.st_uid, metadata.st_gid)
            os.chmod(temporary, stat.S_IMODE(metadata.st_mode))
            os.fsync(draft.fileno())
            draft.close()
            if path.read_bytes() != expected:
                raise DeploymentError("compose.env changed during the release")
            os.replace(temporary, path)
        finally:
            temporary.unlink(missing_ok=True)


def deploy(config, image, revision):
    if not IMAGE_REFERENCE.fullmatch(image) or not REVISION.fullmatch(revision):
        raise DeploymentError("Expected an immutable Tokyo image and its 40-character revision")

    with locked_project(config):
        raw_env = config.env_file.read_bytes()
        settings = list(IMAGE_SETTING.finditer(raw_env))
        if len(settings) != 1:
            raise DeploymentError("Expected exactly one UNIFIED_IMAGE entry in compose.env")
        setting = settings[0]
        previous = setting[1].decode("ascii", errors="replace")
        if not IMAGE_REFERENCE.fullmatch(previous):
            raise DeploymentError("The current Compose image is not an immutable Tokyo image")
        verify_compose_image(config, previous)
        baseline = snapshot(config)
        previous_id, previous_platform, _ = inspect_image(previous)
        if previous_platform != "linux/amd64" or any(
            (baseline[service].image, baseline[service].image_id) != (previous, previous_id)
            for service in APPLICATIONS
        ):
            raise DeploymentError("The running images do not match the existing Compose image")
        check_ready()

        if image == previous:
            if inspect_image(image)[2] != revision:
                raise DeploymentError("The running image does not match the approved revision")
            return False

        docker("image", "pull", "--platform", "linux/amd64", image, timeout=240)
        image_id, platform, source_revision = inspect_image(image)
        if (platform, source_revision) != ("linux/amd64", revision):
            raise DeploymentError("The pulled image does not match the approved revision and platform")
        verify_compose_image(config, image, overridden=True)
        verify_document_volumes(config, baseline, image)

        replacement = raw_env[:setting.start(1)] + image.encode("ascii") + raw_env[setting.end(1):]
        if config.env_file.read_bytes() != raw_env:
            raise DeploymentError("compose.env changed before the release could start")
        try:
            apply_image(config, image)
            verify_runtime(config, baseline, image, image_id)
            atomic_replace(config.env_file, raw_env, replacement)
            verify_compose_image(config, image)
        except BaseException as release_error:
            handlers = {sig: signal.signal(sig, signal.SIG_IGN) for sig in set(INTERRUPT_SIGNALS)}
            try:
                apply_image(config, previous)
                verify_runtime(config, baseline, previous, previous_id)
                current_env = config.env_file.read_bytes()
                if current_env == replacement:
                    atomic_replace(config.env_file, replacement, raw_env)
                elif current_env != raw_env:
                    raise DeploymentError("compose.env changed outside the release")
                verify_compose_image(config, previous)
            except BaseException:
                raise DeploymentError("Automatic rollback could not be verified. Inspect the Tokyo project manually.") from None
            finally:
                for sig, handler in handlers.items():
                    signal.signal(sig, handler)
            reason = str(release_error) if isinstance(release_error, DeploymentError) else "Release failed."
            raise DeploymentError(f"{reason} The previous application image and readiness were restored.") from None
        return True


def interrupted(_signum, _frame):
    raise InterruptedError


def main():
    if len(sys.argv) != 1 or os.geteuid() != 0:
        print("Run the configured Tokyo deployment command without arguments.", file=sys.stderr)
        return 1
    for sig in set(INTERRUPT_SIGNALS):
        signal.signal(sig, interrupted)
    try:
        image, revision = parse_release(sys.stdin.buffer.read(1025))
        changed = deploy(load_config(), image, revision)
    except DeploymentError as error:
        print(error, file=sys.stderr)
        return 1
    except (OSError, ValueError):
        print("The Tokyo deployment command could not complete its local checks.", file=sys.stderr)
        return 1
    result = "Deployed" if changed else "Already running"
    print(f"{result} {image} ({revision})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
