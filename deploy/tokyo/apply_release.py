#!/usr/bin/env python3
"""Apply the approved immutable Tokyo API and routed-worker images."""

import base64
from dataclasses import dataclass, field, fields
import hashlib
import json
import math
import os
from pathlib import Path
import re
import signal
import stat
import subprocess
import sys
import tempfile
import time
from urllib.request import HTTPRedirectHandler, ProxyHandler, build_opener


CONFIG_PATH = Path("/etc/sopilot-tokyo-deploy.json")
LOCK_PATH = Path("/run/lock/sopilot-tokyo-deploy.lock")
API_PROJECT = "tokyo-single-api"
WORKER_PROJECT = "tokyo-routed-workers"
API = "tokyo-single-api-unified-1"
INDEX = "tokyo-routed-workers-index-1"
VECTOR = "tokyo-routed-workers-vector-sync-1"
CACHE = "tokyo-single-api-document-list-cache-1"
TARGETS = (API, INDEX, VECTOR)
PROXIES = ("nginx.service", "xray.service")
API_HOST_PORT = 18000
API_REPO = "ghcr.io/heresy0/enterprise-knowledge-tokyo"
VECTOR_REPO = "ghcr.io/heresy0/sopilot-vector-sync-worker"
DIGEST = r"sha256:[0-9a-f]{64}"
OLD_IMAGE = re.compile(rf"(?:[a-z0-9][a-z0-9._:/-]*@)?{DIGEST}")
WORKER_IMAGES = ("TOKYO_INDEX_IMAGE", "TOKYO_VECTOR_IMAGE")
ROUTE_NAME = re.compile(r"[A-Za-z0-9_-]{1,40}")
PROM_POLL = re.compile(rb'^enterprise_vector_sync_worker_last_successful_poll_timestamp_seconds\{route="([A-Za-z0-9_-]+)"\}[ \t]+([^\r\n ]+)$', re.M)
ENV = {"PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin", "HOME": "/root"}


@dataclass(frozen=True)
class Config:
    api_project_dir: Path
    api_compose_file: Path
    worker_project_dir: Path
    worker_compose_file: Path
    worker_env_file: Path
    worker_mounts_file: Path
    worker_routes_file: Path


@dataclass(frozen=True)
class Release:
    api_image: str
    vector_image: str
    revision: str
    registry_user: str
    registry_token: str = field(repr=False)


def require(value, message):
    if not value:
        raise RuntimeError(message)


def json_object(payload):
    def unique(pairs):
        result = {}
        for key, value in pairs:
            require(key not in result, "Duplicate JSON key")
            result[key] = value
        return result

    try:
        result = json.loads(payload, object_pairs_hook=unique)
    except (UnicodeError, ValueError, RecursionError):
        raise RuntimeError("Invalid JSON object") from None
    require(isinstance(result, dict), "Expected a JSON object")
    return result


def parse_release(payload):
    require(0 < len(payload) <= 4096, "Invalid release request length")
    values = json_object(payload)
    require(set(values) == {"api_image", "vector_image", "revision", "registry_user", "registry_token"}
            and all(isinstance(value, str) for value in values.values()), "Unexpected release request fields")
    require(re.fullmatch(re.escape(API_REPO) + "@" + DIGEST, values["api_image"])
            and re.fullmatch(re.escape(VECTOR_REPO) + "@" + DIGEST, values["vector_image"])
            and re.fullmatch(r"[0-9a-f]{40}", values["revision"]), "Invalid image digest or source revision")
    actor, token = values["registry_user"], values["registry_token"]
    require((re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?", actor)
             or re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,63}[A-Za-z0-9])?\[bot\]", actor))
            and re.fullmatch(r"[A-Za-z0-9_.-]{20,2048}", token), "Invalid registry credentials")
    return Release(**values)


def replace_api_image(raw, image):
    model = json_object(raw)
    try:
        old = model["services"]["unified"]["image"]
    except (KeyError, TypeError):
        raise RuntimeError("Missing unified service image") from None
    require(isinstance(old, str) and OLD_IMAGE.fullmatch(old), "Current API image is not pinned")
    matcher = re.compile(rb'("image"[ \t\r\n]*:[ \t\r\n]*)' + re.escape(json.dumps(old).encode()))
    changed, count = matcher.subn(lambda match: match[1] + json.dumps(image).encode(), raw)
    model["services"]["unified"]["image"] = image
    require(count == 1 and json_object(changed) == model, "The API image field is not uniquely editable")
    return changed, old


def replace_worker_images(raw, api_image, vector_image):
    old = {}
    for key, proposed in zip(WORKER_IMAGES, (api_image, vector_image), strict=True):
        encoded = key.encode()
        pattern = re.compile(rb"(?m)^[ \t]*(?:export[ \t]+)?" + encoded + rb"[ \t]*=[^\r\n]*")
        matches = list(pattern.finditer(raw))
        require(len(matches) == 1 and matches[0][0].startswith(encoded + b"="), "Worker image field is missing or duplicated")
        entry = matches[0]
        try:
            current = entry[0][len(encoded) + 1:].decode("ascii")
        except UnicodeError:
            raise RuntimeError("Invalid current Worker image") from None
        require(OLD_IMAGE.fullmatch(current), "Current Worker image is not pinned")
        old[key] = current
        raw = raw[:entry.start()] + encoded + b"=" + proposed.encode() + raw[entry.end():]
    return raw, old


def enabled_routes(raw):
    payload = json_object(raw)
    routes = payload.get("routes")
    require(isinstance(routes, list) and routes, "Worker route manifest is empty or invalid")
    names, enabled = set(), set()
    for row in routes:
        require(isinstance(row, dict) and isinstance(row.get("name"), str), "Invalid Worker route")
        name, active = row["name"], row.get("index_enabled", True)
        require(ROUTE_NAME.fullmatch(name) and name not in names and isinstance(active, bool), "Invalid or duplicate Worker route")
        names.add(name)
        if active:
            enabled.add(name)
    require(enabled, "No Worker route is enabled")
    return enabled


def fresh_vector_routes(metrics, routes, started_at, now=None):
    values = {}
    now = time.time() if now is None else now
    for match in PROM_POLL.finditer(metrics):
        name = match[1].decode("ascii")
        if name in values:
            return False
        try:
            timestamp = float(match[2])
        except ValueError:
            return False
        if not math.isfinite(timestamp):
            return False
        values[name] = timestamp
    return bool(routes) and set(values) == routes and all(started_at <= value <= now + 2 for value in values.values())


def checked_path(path, *, directory=False, private=False):
    require(path.is_absolute() and path.resolve() == path, "Deployment paths must be absolute and free of symlinks")
    info = path.lstat()
    for parent in path.parents:
        parent_info = parent.stat()
        require(parent_info.st_uid == 0 and not parent_info.st_mode & 0o022, "Unsafe deployment path parent")
    require((stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode))
            and info.st_uid == 0 and not info.st_mode & (0o077 if private else 0o022), "Unsafe deployment path")
    return info


def load_config(path=CONFIG_PATH):
    info = checked_path(path, private=True)
    require(info.st_size <= 4096, "Deployment config is too large")
    payload = json_object(path.read_bytes())
    require(set(payload) == {field.name for field in fields(Config)} and
            all(isinstance(value, str) and value for value in payload.values()), "Unexpected deployment config fields")
    config = Config(**{key: Path(value) for key, value in payload.items()})
    for base, paths in (
        (config.api_project_dir, (config.api_compose_file,)),
        (config.worker_project_dir, (config.worker_compose_file, config.worker_env_file,
                                    config.worker_mounts_file, config.worker_routes_file)),
    ):
        checked_path(base, directory=True)
        for item in paths:
            checked_path(item)
            require(item.is_relative_to(base), "Deployment config points outside its reviewed project directory")
    require(config.api_project_dir != config.worker_project_dir, "API and Worker projects must be disjoint")
    return config


def atomic_replace(path, expected, replacement):
    info = checked_path(path)
    require(path.read_bytes() == expected, "A deployment settings file changed concurrently")
    if expected == replacement:
        return
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".sopilot-release-", delete=False) as file:
        staged = Path(file.name)
        try:
            file.write(replacement)
            file.flush()
            os.fchown(file.fileno(), info.st_uid, info.st_gid)
            os.fchmod(file.fileno(), stat.S_IMODE(info.st_mode))
            os.fsync(file.fileno())
            staged.replace(path)
            directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            staged.unlink(missing_ok=True)


def backup_config(config, old_api, old_workers, old_refs):
    """Keep private original bytes for recovery after a process or power loss."""
    folder = Path(tempfile.mkdtemp(prefix=".sopilot-release-recovery-", dir=config.api_project_dir))
    summary = {"api_compose_file": str(config.api_compose_file), "worker_env_file": str(config.worker_env_file),
               "images": old_refs}
    for filename, data in (("api-compose.json", old_api), ("worker-compose.env", old_workers),
                           ("receipt.json", json.dumps(summary).encode())):
        fd = os.open(folder / filename, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
    for path in (folder, config.api_project_dir):
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def execute(*args, timeout=45):
    try:
        result = subprocess.run(args, env=ENV, capture_output=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        raise RuntimeError(f"{args[0]} operation did not complete") from None
    require(result.returncode == 0, f"{args[0]} operation failed ({result.returncode})")
    return result.stdout


def pull_images(release):
    auth = base64.b64encode(f"{release.registry_user}:{release.registry_token}".encode("ascii")).decode("ascii")
    with tempfile.TemporaryDirectory(prefix="sopilot-ghcr-", dir="/run") as directory:
        path = Path(directory) / "config.json"
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump({"auths": {"ghcr.io": {"auth": auth}}}, stream)
        for reference in (release.api_image, release.vector_image):
            execute("docker", "--config", directory, "image", "pull", reference, timeout=150)


def compose(config, project, *args, timeout=45):
    if project == API_PROJECT:
        directory, env_file = config.api_project_dir, "/dev/null"
        files = ("-f", str(config.api_compose_file))
    else:
        require(project == WORKER_PROJECT, "Unexpected Compose project")
        directory, env_file = config.worker_project_dir, config.worker_env_file
        files = ("-f", str(config.worker_compose_file), "-f", str(config.worker_mounts_file))
    return execute("docker", "compose", "--project-name", project, "--project-directory", str(directory),
                   "--env-file", str(env_file), *files, *args, timeout=timeout)


def inspect(*names):
    return {row["Name"].lstrip("/"): row for row in json.loads(execute("docker", "container", "inspect", *names))}


def image_id(reference, *, revision=None):
    model = json.loads(execute("docker", "image", "inspect", reference))[0]
    require((model["Os"], model["Architecture"]) == ("linux", "amd64"), "The candidate image platform is not linux/amd64")
    if revision is not None:
        require((model["Config"].get("Labels") or {}).get("org.opencontainers.image.revision") == revision,
                "The image does not identify the approved source revision")
    return model["Id"]


def snapshot(config):
    rows = inspect(*TARGETS)
    expected = {
        API: (API_PROJECT, "unified", config.api_project_dir, (config.api_compose_file,)),
        INDEX: (WORKER_PROJECT, "index", config.worker_project_dir, (config.worker_compose_file, config.worker_mounts_file)),
        VECTOR: (WORKER_PROJECT, "vector-sync", config.worker_project_dir, (config.worker_compose_file, config.worker_mounts_file)),
    }
    for name, (project, service, directory, files) in expected.items():
        row = rows[name]
        labels = row["Config"]["Labels"]
        require(labels.get("com.docker.compose.project") == project and labels.get("com.docker.compose.service") == service
                and labels.get("com.docker.compose.project.working_dir") == str(directory)
                and labels.get("com.docker.compose.project.config_files") == ",".join(map(str, files)),
                "The live container is outside the reviewed Compose project")
    return rows


def runtime_shape(row):
    host = row["HostConfig"]
    return {"mounts": sorted((m["Type"], m["Source"], m["Destination"], m["RW"]) for m in row["Mounts"]),
            "networks": set(row["NetworkSettings"]["Networks"]), "ports": host["PortBindings"],
            "restart": host["RestartPolicy"], "memory": host["Memory"], "cpus": host["NanoCpus"],
            "command": row["Config"]["Cmd"]}


def operating_state():
    names = execute("docker", "ps", "--format", "{{.Names}}").decode().splitlines()
    require(CACHE in names, "The document list cache is not running")
    protected_names = [name for name in names if name not in TARGETS]
    containers = {name: (row["Id"], row["State"]["StartedAt"])
                  for name, row in inspect(*protected_names).items()}
    proxy = {name: execute("systemctl", "show", name, "-p", "ActiveState", "-p", "InvocationID", "-p", "MainPID")
             for name in PROXIES}
    require(all(b"ActiveState=active" in value for value in proxy.values()), "An existing Tokyo host proxy is inactive")
    return containers, proxy


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def api_ready():
    opener = build_opener(ProxyHandler({}), NoRedirect())
    fingerprints = []
    for prefix in ("", "/erp", "/mes"):
        address = f"http://127.0.0.1:{API_HOST_PORT}" + prefix
        with opener.open(address + "/health/ready", timeout=6) as response:
            status = json.load(response)
            require(response.status == 200 and all(status.get(key) == "up" for key in ("database", "redis", "milvus")),
                    "A workspace is not ready through the API loopback port")
        with opener.open(address + "/ui/config", timeout=6) as response:
            config = json.load(response)
            require(response.status == 200 and config.get("base_path") == prefix, "A workspace prefix changed")
            fingerprints.append(hashlib.sha256(json.dumps(config, sort_keys=True).encode()).digest())
    return fingerprints


def ensure_workers_stopped(config):
    def running():
        return set(execute("docker", "ps", "--format", "{{.Names}}").decode().splitlines())

    active = running()
    for name, service in ((VECTOR, "vector-sync"), (INDEX, "index")):
        if name in active:
            labels = inspect(name)[name]["Config"]["Labels"]
            require(labels.get("com.docker.compose.project") == WORKER_PROJECT
                    and labels.get("com.docker.compose.service") == service, "Unexpected Worker ownership during stop")
            compose(config, WORKER_PROJECT, "stop", "--timeout", "60", service, timeout=75)
    require(not running() & {INDEX, VECTOR}, "Workers did not stop")


def create(config, project, service, *, wait=True):
    command = ["up", "-d", "--force-recreate", "--no-deps", "--no-build", "--pull", "never"]
    if wait:
        command += ["--wait", "--wait-timeout", "120"]
    compose(config, project, *command, service, timeout=155 if wait else 45)


def verify_api_binding(row):
    expected = {"8000/tcp": [{"HostIp": "127.0.0.1", "HostPort": str(API_HOST_PORT)}]}
    for bindings in (row["HostConfig"].get("PortBindings"), row["NetworkSettings"].get("Ports")):
        require({port: targets for port, targets in (bindings or {}).items() if targets} == expected,
                "The unified API must publish only 127.0.0.1:18000 to container port 8000")


def verify_runtime(config, baseline, images, expected_refs, *, fresh=False):
    rows = snapshot(config)
    verify_api_binding(rows[API])
    for name in TARGETS:
        row = rows[name]
        require(row["State"]["Running"] and row["Image"] == images[name] and row["Config"]["Image"] == expected_refs[name]
                and (not fresh or not row["RestartCount"]) and runtime_shape(row) == runtime_shape(baseline[name]),
                "A deployed service does not match its configured image, mounts, ports or network")
        if name != VECTOR:
            require(row["State"].get("Health", {}).get("Status") == "healthy", "A deployed service is not healthy")


def verify_vector(routes, started_at, deadline=42):
    probe = ("from urllib.request import ProxyHandler,build_opener;import sys;"
             "get=build_opener(ProxyHandler({})).open;"
             "sys.stdout.buffer.write(get('http://tokyo-routed-workers-vector-sync-1:9091/metrics',timeout=4).read(1048577))")
    stop = time.monotonic() + deadline
    while time.monotonic() < stop:
        try:
            metrics = execute("docker", "exec", INDEX, "python", "-c", probe, timeout=8)
        except RuntimeError:
            pass
        else:
            if len(metrics) <= 1048576 and fresh_vector_routes(metrics, routes, started_at):
                return
        time.sleep(2)
    raise RuntimeError("Go Worker did not report a fresh successful poll for each enabled route")


def rendered(config):
    return {project: json_object(compose(config, project, "config", "--format", "json"))
            for project in (API_PROJECT, WORKER_PROJECT)}


def preserve_rendered(config, baseline, refs):
    result = rendered(config)
    for project, service, name in ((API_PROJECT, "unified", API), (WORKER_PROJECT, "index", INDEX),
                                   (WORKER_PROJECT, "vector-sync", VECTOR)):
        require(result[project]["services"][service]["image"] == refs[name], "Unexpected resolved Compose image")
        result[project]["services"][service]["image"] = baseline[project]["services"][service]["image"]
    require(result == baseline, "Rendered Compose changed beyond the approved image fields")


def start_workers(config):
    create(config, WORKER_PROJECT, "index")
    started_at = time.time()
    create(config, WORKER_PROJECT, "vector-sync", wait=False)
    return started_at


def deploy(config, release):
    old_api, old_workers = config.api_compose_file.read_bytes(), config.worker_env_file.read_bytes()
    routes_raw = config.worker_routes_file.read_bytes()
    routes = enabled_routes(routes_raw)
    next_api, api_original = replace_api_image(old_api, release.api_image)
    next_workers, worker_original = replace_worker_images(old_workers, release.api_image, release.vector_image)
    old_refs = {API: api_original, INDEX: worker_original[WORKER_IMAGES[0]], VECTOR: worker_original[WORKER_IMAGES[1]]}
    new_refs = {API: release.api_image, INDEX: release.api_image, VECTOR: release.vector_image}
    baseline = snapshot(config)
    protected = operating_state()
    api_config = api_ready()
    old_ids = {name: image_id(ref) for name, ref in old_refs.items()}
    verify_runtime(config, baseline, old_ids, old_refs)
    old_model = rendered(config)
    preserve_rendered(config, old_model, old_refs)
    pull_images(release)
    python = image_id(release.api_image, revision=release.revision)
    vector = image_id(release.vector_image, revision=release.revision)
    approved_ids = {API: python, INDEX: python, VECTOR: vector}
    current = snapshot(config)
    require(operating_state() == protected and all(current[name]["Id"] == baseline[name]["Id"] for name in TARGETS),
            "Runtime changed while retrieving the approved images")
    require(config.api_compose_file.read_bytes() == old_api and config.worker_env_file.read_bytes() == old_workers
            and config.worker_routes_file.read_bytes() == routes_raw, "Reviewed deployment inputs changed before rollout")
    if old_refs == new_refs:
        verify_vector(routes, time.time() - 15)
        return False

    backup_config(config, old_api, old_workers, old_refs)
    attempted_api = False
    try:
        ensure_workers_stopped(config)
        atomic_replace(config.api_compose_file, old_api, next_api)
        atomic_replace(config.worker_env_file, old_workers, next_workers)
        preserve_rendered(config, old_model, new_refs)
        attempted_api = True
        create(config, API_PROJECT, "unified")
        require(api_ready() == api_config, "Workspace OIDC metadata changed after API recreation")
        started_at = start_workers(config)
        verify_vector(routes, started_at)
        verify_runtime(config, baseline, approved_ids, new_refs, fresh=True)
        require(operating_state() == protected and config.worker_routes_file.read_bytes() == routes_raw,
                "An existing cache, protected service, host proxy or Worker route changed")
        require(api_ready() == api_config, "Workspace OIDC metadata changed after Worker recreation")
    except BaseException:
        for sig in (signal.SIGHUP, signal.SIGINT, signal.SIGTERM):
            signal.signal(sig, signal.SIG_IGN)
        try:
            ensure_workers_stopped(config)
            originals = ((config.api_compose_file, old_api, next_api),
                         (config.worker_env_file, old_workers, next_workers))
            current_files = [path.read_bytes() for path, _, _ in originals]
            require(all(current in (old, new) for current, (_, old, new) in zip(current_files, originals, strict=True)),
                    "Deployment configuration changed during rollback")
            for current, (path, old, _) in zip(current_files, originals, strict=True):
                atomic_replace(path, current, old)
            preserve_rendered(config, old_model, old_refs)
            if attempted_api:
                create(config, API_PROJECT, "unified")
            started_at = start_workers(config)
            verify_vector(routes, started_at)
            verify_runtime(config, baseline, old_ids, old_refs)
            require(operating_state() == protected and api_ready() == api_config,
                    "Protected services or workspace readiness failed rollback verification")
        except Exception:
            raise RuntimeError("Release failed and rollback could not be verified; inspect the Tokyo projects") from None
        raise RuntimeError("Release failed; original image references, files and runtime checks were restored") from None
    return True


def interrupt(_signum, _frame):
    raise RuntimeError("Release interrupted")


def main():
    import fcntl

    require(os.geteuid() == 0 and len(sys.argv) == 1, "Run the restricted release helper as root without positional arguments")
    release = parse_release(sys.stdin.buffer.read(4097))
    config = load_config()
    fd = os.open(LOCK_PATH, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        for sig in (signal.SIGHUP, signal.SIGINT, signal.SIGTERM):
            signal.signal(sig, interrupt)
        changed = deploy(config, release)
    print("Tokyo release applied and checked." if changed else "The approved Tokyo images are already running and checked.")


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, OSError, KeyError, ValueError, TypeError) as error:
        print(str(error) if isinstance(error, RuntimeError) else f"Tokyo release operation failed ({type(error).__name__}).",
              file=sys.stderr)
        raise SystemExit(1) from None
