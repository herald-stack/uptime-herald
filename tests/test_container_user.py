# Uptime Herald - https://uptimeherald.org
# Copyright (C) 2026 Uptime Herald Authors
# SPDX-License-Identifier: AGPL-3.0-only
"""
test_container_user.py - Tests that the container runs as the user ID set in .env.

The compose files take the user and group IDs from UPTIMEHERALD_UID and
UPTIMEHERALD_GID in .env, and run as 1000:1000 when they are not set. These tests
build the image from the Dockerfile, start the real compose files (MariaDB and
Postgres) with a credential in credentials.d owned by that user at mode 0600, and check
that the process runs as that user and reads the file. A user ID that the image has no
account for would otherwise stop Python from starting.

Skipped by default -- set CONTAINER_USER_TEST=1 to opt in. Needs a real Docker
daemon with the compose plugin and network access to pull images (CI sets it), and
the default configuration files (config.default.yaml and the others) in the
repository folder.
"""

import os
import re
import shutil
import subprocess
import time
import uuid
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(
    os.environ.get("CONTAINER_USER_TEST") != "1",
    reason="set CONTAINER_USER_TEST=1 to run the container user tests "
           "(needs Docker and network access)",
)

REPO_ROOT = Path(__file__).resolve().parent.parent
IMAGE = "uh-container-user-test"
INIT_IMAGE = "uh-container-user-test-init"
CONFIG_FILES = ["alerts", "config", "maintenance", "monitors", "tags", "theme"]

CREDENTIALS = "username = a\npassword = b\n"
EXTRA_MONITORS = (
    '  - name: "Login test"\n'
    "    type: http\n"
    '    url: "http://localhost:8080/health"\n'
    '    credentials: "t"\n'
)

# Reads /api/status from inside the container. It answers 503 while the
# configuration has an error, such as a credentials.d file the user can't read.
PROBE = (
    "import urllib.request, urllib.error\n"
    "try:\n"
    "    print(urllib.request.urlopen('http://localhost:8080/api/status').status)\n"
    "except urllib.error.HTTPError as e:\n"
    "    print(e.code)\n"
    "except Exception:\n"
    "    print(0)\n"
)


def _run(cmd, cwd=None, timeout=300, env=None):
    return subprocess.run(
        cmd, cwd=cwd, env=env, stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT, text=True, timeout=timeout, check=False,
    )


@pytest.fixture(scope="module")
def built_image():
    result = _run(["docker", "build", "-t", IMAGE, str(REPO_ROOT)], timeout=1800)
    assert result.returncode == 0, result.stdout[-3000:]
    # The Postgres compose file pulls the postgres-init image of its own version,
    # which is not published until that version is released. The test builds it
    # from this checkout instead, as it does the app image.
    result = _run([
        "docker", "build", "-t", INIT_IMAGE,
        "-f", str(REPO_ROOT / "docker" / "postgres-init" / "Dockerfile"),
        str(REPO_ROOT),
    ], timeout=1800)
    assert result.returncode == 0, result.stdout[-3000:]
    yield IMAGE
    _run(["docker", "rmi", "-f", IMAGE, INIT_IMAGE])


def _write_stack(tmp_path, engine, ids):
    """A throwaway copy of the real compose file for the engine, with unique
    container names, the built images, and no published port."""
    name = "uhuser-" + uuid.uuid4().hex[:8]
    text = (REPO_ROOT / "deploy" / engine / "docker-compose.yaml").read_text()
    text = re.sub(r"(container_name: )(\S+)", rf"\1{name}-\2", text)
    text = re.sub(r"image: ghcr\.io/\S+/uptime-herald:\S+", f"image: {IMAGE}", text)
    init_image = r"image: ghcr\.io/\S+/uptimeherald-postgres-init:\S+"
    text = re.sub(init_image, f"image: {INIT_IMAGE}", text)
    text = re.sub(r'\n    ports:\n      - "8080:8080"', "", text)
    (tmp_path / "docker-compose.yaml").write_text(text)

    config = tmp_path / "config"
    config.mkdir()
    for stem in CONFIG_FILES:
        shutil.copy(REPO_ROOT / f"{stem}.default.yaml", config / f"{stem}.yaml")
    with open(config / "monitors.yaml", "a") as handle:
        handle.write(EXTRA_MONITORS)
    (config / "credentials.d").mkdir()
    (config / "credentials.d" / "t.ini").write_text(CREDENTIALS)
    os.chmod(config / "credentials.d" / "t.ini", 0o600)
    os.chmod(config / "credentials.d", 0o700)

    lines = [
        "MARIADB_ROOT_PASSWORD=container-user-test",
        "POSTGRES_ROOT_PASSWORD=container-user-test",
        "DB_NAME=uptimeherald",
        "DB_USER=uptimeherald",
        "DB_PASSWORD=container-user-test",
    ]
    if ids:
        lines += [f"UPTIMEHERALD_UID={ids[0]}", f"UPTIMEHERALD_GID={ids[1]}"]
        owner = f"{ids[0]}:{ids[1]}"
    else:
        owner = "1000:1000"
    (tmp_path / ".env").write_text("\n".join(lines) + "\n")

    # The runner's own account owns the files. A throwaway root container hands
    # credentials.d to the user the container will run as.
    result = _run([
        "docker", "run", "--rm", "--user", "0", "-v", f"{config}:/c",
        "--entrypoint", "chown",
        IMAGE, "-R", owner, "/c/credentials.d",
    ])
    assert result.returncode == 0, result.stdout
    return f"{name}-uptimeherald", name


def _wait_for_status(container, seconds=150):
    deadline = time.time() + seconds
    code = "0"
    while time.time() < deadline:
        result = _run(["docker", "exec", container, "python", "-c", PROBE], timeout=30)
        code = result.stdout.strip().splitlines()[-1] if result.stdout.strip() else "0"
        if code == "200":
            return code
        time.sleep(5)
    return code


@pytest.mark.parametrize("engine", ["mariadb", "postgres"])
@pytest.mark.parametrize(
    "ids,expected",
    [((1234, 1234), "1234:1234"), (None, "1000:1000")],
    ids=["own-user-id", "default-1000"],
)
def test_container_runs_as_the_configured_user(
    built_image, tmp_path, engine, ids, expected,
):
    container, project = _write_stack(tmp_path, engine, ids)
    env = dict(os.environ, COMPOSE_PROJECT_NAME=project)
    try:
        up = _run(["docker", "compose", "up", "-d"], cwd=tmp_path, timeout=900, env=env)
        assert up.returncode == 0, up.stdout[-3000:]

        code = _wait_for_status(container)
        logs = _run(["docker", "logs", container]).stdout[-3000:]
        assert code == "200", f"/api/status answered {code}\n{logs}"

        who = _run(["docker", "exec", container, "id", "-u"]).stdout.strip()
        group = _run(["docker", "exec", container, "id", "-g"]).stdout.strip()
        assert f"{who}:{group}" == expected
    finally:
        _run(["docker", "compose", "down", "-v"], cwd=tmp_path, timeout=300, env=env)


def test_container_refuses_to_run_as_root(built_image, tmp_path):
    container, project = _write_stack(tmp_path, "mariadb", (0, 0))
    env = dict(os.environ, COMPOSE_PROJECT_NAME=project)
    try:
        up = _run(["docker", "compose", "up", "-d"], cwd=tmp_path, timeout=900, env=env)
        assert up.returncode == 0, up.stdout[-3000:]

        deadline = time.time() + 150
        logs = ""
        while time.time() < deadline and "running as root" not in logs:
            time.sleep(5)
            logs = _run(["docker", "logs", container]).stdout
        assert "Uptime Herald is running as root (user ID 0)" in logs, logs[-3000:]
        assert "Monitoring is not running" in logs

        code = _run(
            ["docker", "exec", container, "python", "-c", PROBE], timeout=30,
        ).stdout.strip().splitlines()[-1]
        assert code == "503"
    finally:
        _run(["docker", "compose", "down", "-v"], cwd=tmp_path, timeout=300, env=env)
