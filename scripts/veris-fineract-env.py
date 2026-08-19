#!/usr/bin/env python3
# Licensed to the Apache Software Foundation (ASF) under one
# or more contributor license agreements. See the NOTICE file
# distributed with this work for additional information
# regarding copyright ownership. The ASF licenses this file
# to you under the Apache License, Version 2.0 (the
# "License"); you may not use this file except in compliance
# with the License. You may obtain a copy of the License at
#
# https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing,
# software distributed under the License is distributed on an
# "AS IS" BASIS, WITHOUT WARRANTIES OR CONDITIONS OF ANY
# KIND, either express or implied. See the License for the
# specific language governing permissions and limitations
# under the License.
"""Run an isolated, revision-attested Fineract/PostgreSQL environment."""

from __future__ import annotations

import argparse
import json
import os
import re
import ssl
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.error import URLError
from urllib.request import urlopen


PROJECT_ROOT = Path(__file__).resolve().parents[1]
RUNTIME_MANIFEST_PATH = PROJECT_ROOT / "config/veris/runtime.json"
DEFAULT_STATE_DIRECTORY = PROJECT_ROOT / ".veris-runtime"
NAME_PATTERN = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,38}[a-z0-9])?")
EXTERNAL_ID_PATTERN = re.compile(r"veris-[0-9a-f]{32}")


class RuntimeErrorWithCommand(RuntimeError):
    """A Docker command failed without exposing process environment values."""


def _run(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        args,
        cwd=PROJECT_ROOT,
        check=False,
        capture_output=True,
        text=True,
    )
    if check and result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        raise RuntimeErrorWithCommand(
            f"Command {args[0]} {args[1] if len(args) > 1 else ''} failed: {detail}"
        )
    return result


def _manifest() -> dict[str, Any]:
    return json.loads(RUNTIME_MANIFEST_PATH.read_text(encoding="utf-8"))


def _validate_name(value: str) -> str:
    if not NAME_PATTERN.fullmatch(value):
        raise ValueError("Runtime name must be a lowercase Docker-safe identifier")
    return value


def _state_path(state_directory: Path, name: str) -> Path:
    return state_directory / f"{name}.json"


def _read_state(state_directory: Path, name: str) -> dict[str, Any]:
    path = _state_path(state_directory, name)
    if not path.exists():
        raise FileNotFoundError(f"Runtime state does not exist: {path}")
    return json.loads(path.read_text(encoding="utf-8"))


def _write_state(state_directory: Path, name: str, value: dict[str, Any]) -> None:
    state_directory.mkdir(parents=True, exist_ok=True)
    path = _state_path(state_directory, name)
    temporary = path.with_suffix(".json.tmp")
    temporary.write_text(
        json.dumps(value, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    os.chmod(temporary, 0o600)
    temporary.replace(path)


def _container_exists(name: str) -> bool:
    result = _run("docker", "inspect", name, check=False)
    return result.returncode == 0


def _container_state(name: str) -> str:
    result = _run(
        "docker", "inspect", "--format", "{{.State.Status}}", name, check=False
    )
    return result.stdout.strip() if result.returncode == 0 else "missing"


def _remove_runtime_objects(name: str) -> None:
    for container in (f"{name}-api", f"{name}-db"):
        if _container_exists(container):
            _run("docker", "rm", "-f", container)
    _run("docker", "network", "rm", name, check=False)


def _ensure_image(reference: str) -> None:
    if _run("docker", "image", "inspect", reference, check=False).returncode != 0:
        _run("docker", "pull", reference)


def _wait_for_database(container: str, timeout_seconds: int) -> None:
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        result = _run(
            "docker",
            "inspect",
            "--format",
            "{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}",
            container,
            check=False,
        )
        if result.stdout.strip() == "healthy":
            return
        if _container_state(container) == "exited":
            raise RuntimeError("PostgreSQL exited before becoming healthy")
        time.sleep(1)
    raise TimeoutError("PostgreSQL did not become healthy before the timeout")


def _get_json(url: str) -> dict[str, Any]:
    context = ssl._create_unverified_context()  # noqa: SLF001 - localhost fixture
    with urlopen(url, context=context, timeout=3) as response:  # noqa: S310
        value = json.loads(response.read().decode("utf-8"))
    if not isinstance(value, dict):
        raise RuntimeError(f"Expected JSON object from {url}")
    return value


def _wait_for_fineract(base_origin: str, health_path: str, timeout_seconds: int) -> None:
    deadline = time.monotonic() + timeout_seconds
    last_error = "not ready"
    while time.monotonic() < deadline:
        try:
            value = _get_json(base_origin + health_path)
            if value.get("status") == "UP":
                return
            last_error = json.dumps(value, sort_keys=True)
        except (OSError, URLError, TimeoutError, ValueError, json.JSONDecodeError) as exc:
            last_error = str(exc)
        time.sleep(2)
    raise TimeoutError(f"Fineract did not become ready: {last_error}")


def _attest_revision(base_origin: str, manifest: dict[str, Any]) -> dict[str, Any]:
    info = _get_json(base_origin + str(manifest["info_path"]))
    observed = (
        info.get("git", {})
        .get("commit", {})
        .get("id", {})
        .get("full")
    )
    expected = manifest["source_commit"]
    if observed != expected:
        raise RuntimeError(
            f"Fineract image revision mismatch: expected {expected}, observed {observed}"
        )
    return {
        "source_commit": observed,
        "source_branch": info.get("git", {}).get("branch"),
        "build_version": info.get("git", {}).get("build", {}).get("version"),
        "image_reports_dirty": info.get("git", {}).get("dirty"),
    }


def _up(args: argparse.Namespace) -> dict[str, Any]:
    manifest = _manifest()
    name = _validate_name(args.name)
    state_path = _state_path(args.state_directory, name)
    if state_path.exists() and not args.replace:
        state = _read_state(args.state_directory, name)
        if all(
            _container_state(state["containers"][key]) == "running"
            for key in ("database", "fineract")
        ):
            return {"status": "already_running", **state}
        raise RuntimeError("Runtime state exists but its containers are not both running")
    if args.replace:
        _remove_runtime_objects(name)
        state_path.unlink(missing_ok=True)
    elif any(_container_exists(f"{name}-{suffix}") for suffix in ("api", "db")):
        raise RuntimeError("Runtime containers already exist without a matching state file")

    _ensure_image(str(manifest["postgres_image"]))
    _ensure_image(str(manifest["fineract_image"]))
    database_container = f"{name}-db"
    api_container = f"{name}-api"
    _run("docker", "network", "create", name)
    try:
        _run(
            "docker",
            "run",
            "--name",
            database_container,
            "--network",
            name,
            "--network-alias",
            "db",
            "--env-file",
            str(PROJECT_ROOT / "config/docker/env/postgresql.env"),
            "--mount",
            "type=bind,src="
            + str(
                PROJECT_ROOT
                / "config/docker/postgresql/docker-entrypoint-initdb.d/01-init.sh"
            )
            + ",dst=/docker-entrypoint-initdb.d/01-init.sh,readonly",
            "--health-cmd",
            "pg_isready -q -d postgres -U root",
            "--health-interval",
            "2s",
            "--health-timeout",
            "5s",
            "--health-retries",
            "30",
            "--label",
            f"ai.veris.runtime={name}",
            "-d",
            str(manifest["postgres_image"]),
        )
        _wait_for_database(database_container, args.timeout)
        _run(
            "docker",
            "run",
            "--name",
            api_container,
            "--network",
            name,
            "--network-alias",
            "fineract",
            "--env-file",
            str(PROJECT_ROOT / "config/docker/env/fineract.env"),
            "--env-file",
            str(PROJECT_ROOT / "config/docker/env/fineract-common.env"),
            "--env-file",
            str(PROJECT_ROOT / "config/docker/env/fineract-postgresql.env"),
            "-e",
            "JAVA_TOOL_OPTIONS=-Xmx1G",
            "--tmpfs",
            "/tmp:rw,nosuid,size=256m",
            "-p",
            f"127.0.0.1:{args.port}:{manifest['container_port']}",
            "--label",
            f"ai.veris.runtime={name}",
            "--label",
            f"org.opencontainers.image.revision={manifest['source_commit']}",
            "-d",
            str(manifest["fineract_image"]),
        )
        origin = f"https://127.0.0.1:{args.port}"
        _wait_for_fineract(origin, str(manifest["health_path"]), args.timeout)
        revision = _attest_revision(origin, manifest)
    except Exception:
        _remove_runtime_objects(name)
        raise

    state = {
        "schema_version": "veris.fineract-runtime-state/v1",
        "name": name,
        "started_at": datetime.now(timezone.utc).isoformat(),
        "source_repository": manifest["source_repository"],
        "source_revision": revision,
        "images": {
            "fineract": manifest["fineract_image"],
            "postgres": manifest["postgres_image"],
        },
        "containers": {
            "fineract": api_container,
            "database": database_container,
        },
        "network": name,
        "origin": origin,
        "api_base_url": origin + str(manifest["api_path"]),
        "tenant_id": manifest["tenant_id"],
        "host_port": args.port,
        "database_exposed_to_host": False,
        "fineract_bound_to_loopback": True,
    }
    _write_state(args.state_directory, name, state)
    return {"status": "started", **state}


def _status(args: argparse.Namespace) -> dict[str, Any]:
    state = _read_state(args.state_directory, _validate_name(args.name))
    return {
        **state,
        "container_status": {
            key: _container_state(value) for key, value in state["containers"].items()
        },
    }


def _down(args: argparse.Namespace) -> dict[str, Any]:
    name = _validate_name(args.name)
    state_path = _state_path(args.state_directory, name)
    _remove_runtime_objects(name)
    state_path.unlink(missing_ok=True)
    return {"status": "stopped", "name": name}


def _database_attestation(state: dict[str, Any], external_id: str) -> dict[str, Any]:
    if not EXTERNAL_ID_PATTERN.fullmatch(external_id):
        raise ValueError("Client external ID is not a valid Veris projection ID")
    query = f"""
SELECT 'native_client', COUNT(*) FROM m_client WHERE external_id = '{external_id}'
UNION ALL
SELECT 'scenario_records', COUNT(*) FROM veris_scenario_records r JOIN m_client c ON c.id = r.client_id WHERE c.external_id = '{external_id}'
UNION ALL
SELECT 'transaction_records', COUNT(*) FROM veris_transaction_records r JOIN m_client c ON c.id = r.client_id WHERE c.external_id = '{external_id}'
UNION ALL
SELECT 'evidence_records', COUNT(*) FROM veris_evidence_records r JOIN m_client c ON c.id = r.client_id WHERE c.external_id = '{external_id}'
ORDER BY 1;
""".strip()
    result = _run(
        "docker",
        "exec",
        state["containers"]["database"],
        "psql",
        "-U",
        "postgres",
        "-d",
        "fineract_default",
        "-At",
        "-F",
        "\t",
        "-c",
        query,
    )
    counts: dict[str, int] = {}
    for line in result.stdout.splitlines():
        key, value = line.split("\t", 1)
        counts[key] = int(value)
    return {
        "client_external_id": external_id,
        "database": "postgresql",
        "database_container": state["containers"]["database"],
        "counts": counts,
    }


def _attest(args: argparse.Namespace) -> dict[str, Any]:
    state = _read_state(args.state_directory, _validate_name(args.name))
    manifest = _manifest()
    revision = _attest_revision(state["origin"], manifest)
    result: dict[str, Any] = {
        "status": "attested",
        "name": state["name"],
        "source_revision": revision,
        "images": state["images"],
        "container_status": {
            key: _container_state(value) for key, value in state["containers"].items()
        },
        "health": _get_json(state["origin"] + str(manifest["health_path"])),
    }
    if args.client_external_id:
        result["database_persistence"] = _database_attestation(
            state, args.client_external_id
        )
    return result


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--name", default="veris-fineract")
    parser.add_argument(
        "--state-directory", type=Path, default=DEFAULT_STATE_DIRECTORY
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    up = subparsers.add_parser("up")
    up.add_argument("--port", type=int, default=_manifest()["default_host_port"])
    up.add_argument("--timeout", type=int, default=180)
    up.add_argument("--replace", action="store_true")

    subparsers.add_parser("status")
    subparsers.add_parser("down")

    reset = subparsers.add_parser("reset")
    reset.add_argument("--port", type=int, default=_manifest()["default_host_port"])
    reset.add_argument("--timeout", type=int, default=180)
    reset.set_defaults(replace=True)

    attest = subparsers.add_parser("attest")
    attest.add_argument("--client-external-id")
    return parser


def main() -> None:
    parser = _parser()
    args = parser.parse_args()
    if args.command == "up":
        result = _up(args)
    elif args.command == "reset":
        _down(args)
        result = _up(args)
    elif args.command == "status":
        result = _status(args)
    elif args.command == "down":
        result = _down(args)
    elif args.command == "attest":
        result = _attest(args)
    else:  # pragma: no cover - argparse constrains the command
        parser.error(f"Unsupported command: {args.command}")
    print(json.dumps(result, indent=2, sort_keys=True))


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:  # noqa: BLE001 - command boundary
        print(json.dumps({"status": "error", "error": str(exc)}), file=sys.stderr)
        raise SystemExit(1) from exc
