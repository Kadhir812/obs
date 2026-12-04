import asyncio
import json
import os
import re
import shutil
import signal
import subprocess
import sys
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from ipaddress import ip_address
from pathlib import Path
from threading import RLock
from tempfile import NamedTemporaryFile
from typing import AsyncGenerator
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

PROMETHEUS_CONFIG_PATH = Path(__file__).with_name("prometheus.yml")
PROMETHEUS_STORAGE_PATH = Path(__file__).with_name("prom-data")
PROMETHEUS_EXECUTABLE = Path(shutil.which("prometheus.exe") or r"C:\Prometheus\prometheus.exe")
PROMETHEUS_PORT = 9090
GRAFANA_HOME = Path(__file__).with_name("grafana-13.3.2")
GRAFANA_EXECUTABLE = GRAFANA_HOME / "bin" / "grafana.exe"
GRAFANA_PORT = 3000
GRAFANA_PROVISIONING_PATH = Path(__file__).with_name("grafana-provisioning")
GRAFANA_PROMETHEUS_UID = "workspace-prometheus"
APPLICATIONS_CONFIG_PATH = Path(__file__).with_name("applications.json")
WORKSPACE_ROOT = Path(__file__).resolve().parent
APPLICATION_ID_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,62}\Z")
ENTRYPOINT_PATTERN = re.compile(
    r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*:"
    r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*\Z"
)
UI_PATH = Path(__file__).with_name("templates") / "scrape-configs.html"
MANAGER_HOST = "127.0.0.1"
MAX_DASHBOARD_SIZE = 5 * 1024 * 1024


@dataclass(frozen=True)
class ApplicationSpec:
    app_id: str
    name: str
    description: str
    port: int
    app_directory: str
    entrypoint: str
    dashboard_filename: str = "dashboard.json"
    scrape_job_name: str | None = None


@dataclass
class ManagedApplication:
    process: subprocess.Popen[bytes]


@dataclass
class ManagedPrometheus:
    process: subprocess.Popen[bytes]


@dataclass
class ManagedGrafana:
    process: subprocess.Popen[bytes]


class ScrapeConfigInput(BaseModel):
    job_name: str
    target: str
    metrics_path: str = "/metrics"


class ApplicationInput(BaseModel):
    app_id: str
    name: str
    description: str = ""
    app_directory: str
    entrypoint: str
    port: int


class ApplicationUpdate(BaseModel):
    name: str
    description: str = ""
    app_directory: str
    entrypoint: str
    port: int


class ApplicationScrapeConfigInput(BaseModel):
    job_name: str
    metrics_path: str = "/metrics"


class DashboardJsonInput(BaseModel):
    content: str


def _serialize_application(spec: ApplicationSpec) -> dict[str, object]:
    return {
        "app_id": spec.app_id,
        "name": spec.name,
        "description": spec.description,
        "port": spec.port,
        "app_directory": spec.app_directory,
        "entrypoint": spec.entrypoint,
        "dashboard_filename": spec.dashboard_filename,
        "scrape_job_name": spec.scrape_job_name,
    }


def _write_applications(applications: dict[str, ApplicationSpec]) -> None:
    temp_path = None
    try:
        with NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="",
            dir=APPLICATIONS_CONFIG_PATH.parent,
            prefix=f".{APPLICATIONS_CONFIG_PATH.name}.",
            suffix=".tmp",
            delete=False,
        ) as temp_file:
            temp_path = Path(temp_file.name)
            json.dump(
                [_serialize_application(spec) for spec in applications.values()],
                temp_file,
                indent=2,
            )
            temp_file.write("\n")
        temp_path.replace(APPLICATIONS_CONFIG_PATH)
    finally:
        if temp_path is not None and temp_path.exists():
            temp_path.unlink()


def _load_applications() -> dict[str, ApplicationSpec]:
    if not APPLICATIONS_CONFIG_PATH.is_file():
        return {}
    try:
        records = json.loads(APPLICATIONS_CONFIG_PATH.read_text(encoding="utf-8"))
        applications = {
            record["app_id"]: ApplicationSpec(**record)
            for record in records
        }
    except (OSError, KeyError, TypeError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"Could not load {APPLICATIONS_CONFIG_PATH}: {exc}") from exc
    return applications


APPLICATIONS = _load_applications()
_managed_applications: dict[str, ManagedApplication] = {}
_managed_prometheus: ManagedPrometheus | None = None
_managed_grafana: ManagedGrafana | None = None
_application_lock = asyncio.Lock()
_registry_lock = RLock()
_prometheus_lock = asyncio.Lock()
_grafana_lock = asyncio.Lock()


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncGenerator[None, None]:
    yield
    for managed in list(_managed_applications.values()):
        await _stop_managed_application(managed)
    _managed_applications.clear()
    if _managed_prometheus is not None:
        await _stop_managed_prometheus()
    if _managed_grafana is not None:
        await _stop_managed_grafana()


app = FastAPI(title="Local Application Manager", lifespan=lifespan)


def _resolve_application_directory(directory: str) -> Path:
    relative_path = Path(directory)
    if not directory.strip() or relative_path.is_absolute():
        raise ValueError("Application directory must be a non-empty path inside the workspace.")
    workspace_root = WORKSPACE_ROOT.resolve()
    try:
        resolved_path = (workspace_root / relative_path).resolve(strict=True)
    except OSError as exc:
        raise ValueError("Application directory must already exist inside the workspace.") from exc
    if not resolved_path.is_dir() or workspace_root not in resolved_path.parents:
        raise ValueError("Application directory must already exist inside the workspace.")
    return resolved_path


def _validate_application_fields(
    name: str,
    description: str,
    app_directory: str,
    entrypoint: str,
    port: int,
) -> Path:
    if not name.strip() or len(name) > 100:
        raise HTTPException(status_code=400, detail="Application name must be 1-100 characters.")
    if len(description) > 300:
        raise HTTPException(status_code=400, detail="Description must be 300 characters or fewer.")
    if not 1 <= port <= 65535 or port in (8000, PROMETHEUS_PORT, GRAFANA_PORT):
        raise HTTPException(
            status_code=400,
            detail="Choose a port other than the manager, Prometheus, or Grafana port.",
        )
    if not ENTRYPOINT_PATTERN.fullmatch(entrypoint):
        raise HTTPException(
            status_code=400,
            detail="Entrypoint must be a Python ASGI import path, such as main:app.",
        )
    try:
        return _resolve_application_directory(app_directory)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


def _dashboard_path(spec: ApplicationSpec) -> Path:
    if spec.dashboard_filename not in {"dashboard.json", "visual.json"}:
        raise ValueError("Dashboard file name must be dashboard.json or visual.json.")
    return _resolve_application_directory(spec.app_directory) / spec.dashboard_filename


def _dashboard_filename_for(app_directory: Path) -> str:
    if (app_directory / "dashboard.json").is_file():
        return "dashboard.json"
    if (app_directory / "visual.json").is_file():
        return "visual.json"
    return "dashboard.json"


def _dashboard_for_grafana_provisioning(dashboard: object) -> object:
    if not isinstance(dashboard, dict):
        raise ValueError("Dashboard content must be a JSON object.")

    inputs = dashboard.get("__inputs", [])
    if not isinstance(inputs, list):
        raise ValueError("Dashboard __inputs must be an array.")
    prometheus_inputs = {
        entry["name"]
        for entry in inputs
        if isinstance(entry, dict)
        and entry.get("type") == "datasource"
        and entry.get("pluginId") == "prometheus"
        and isinstance(entry.get("name"), str)
    }
    datasource_replacements = {
        f"${{{name}}}": GRAFANA_PROMETHEUS_UID for name in prometheus_inputs
    }

    def normalize(value: object) -> object:
        if isinstance(value, dict):
            return {
                key: normalize(item)
                for key, item in value.items()
                if key not in {"__inputs", "__requires"}
            }
        if isinstance(value, list):
            return [normalize(item) for item in value]
        if isinstance(value, str):
            return datasource_replacements.get(value, value)
        return value

    return normalize(dashboard)


def _yaml_string(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _remove_provisioned_dashboard(app_id: str) -> None:
    if not APPLICATION_ID_PATTERN.fullmatch(app_id):
        raise ValueError("Application ID cannot be used as a dashboard file name.")
    dashboard_path = GRAFANA_PROVISIONING_PATH / "files" / f"{app_id}.json"
    if dashboard_path.is_file():
        dashboard_path.unlink()


def _write_grafana_provisioning() -> None:
    provisioning_path = GRAFANA_PROVISIONING_PATH
    datasource_path = provisioning_path / "datasources" / "prometheus.yaml"
    dashboard_provider_path = provisioning_path / "dashboards" / "workspace.yaml"
    provisioned_dashboards_path = provisioning_path / "files"
    datasource_path.parent.mkdir(parents=True, exist_ok=True)
    dashboard_provider_path.parent.mkdir(parents=True, exist_ok=True)
    provisioned_dashboards_path.mkdir(parents=True, exist_ok=True)

    with _registry_lock:
        applications = list(APPLICATIONS.values())
    for spec in applications:
        if not APPLICATION_ID_PATTERN.fullmatch(spec.app_id):
            raise ValueError(f"Invalid application ID in registry: {spec.app_id}")
        dashboard_path = _dashboard_path(spec)
        if not dashboard_path.is_file():
            _remove_provisioned_dashboard(spec.app_id)
            continue
        try:
            dashboard = json.loads(dashboard_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError(
                f"Could not prepare {spec.app_directory}/{dashboard_path.name} for Grafana: {exc}"
            ) from exc

        provisioned_path = provisioned_dashboards_path / f"{spec.app_id}.json"
        temp_path = None
        try:
            with NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                newline="",
                dir=provisioned_dashboards_path,
                prefix=f".{spec.app_id}.",
                suffix=".tmp",
                delete=False,
            ) as temp_file:
                temp_path = Path(temp_file.name)
                json.dump(_dashboard_for_grafana_provisioning(dashboard), temp_file, indent=2)
                temp_file.write("\n")
            temp_path.replace(provisioned_path)
        finally:
            if temp_path is not None and temp_path.exists():
                temp_path.unlink()

    datasource_path.write_text(
        "\n".join(
            [
                "apiVersion: 1",
                "datasources:",
                "  - name: Workspace Prometheus",
                "    type: prometheus",
                f"    uid: {GRAFANA_PROMETHEUS_UID}",
                "    access: proxy",
                "    url: http://127.0.0.1:9090",
                "    isDefault: true",
                "    editable: true",
                "",
            ]
        ),
        encoding="utf-8",
    )
    dashboard_provider_path.write_text(
        "\n".join(
            [
                "apiVersion: 1",
                "providers:",
                "  - name: Workspace",
                "    orgId: 1",
                "    folder: Workspace",
                "    type: file",
                "    disableDeletion: false",
                "    editable: true",
                "    updateIntervalSeconds: 10",
                "    options:",
                f"      path: {_yaml_string(str(provisioned_dashboards_path.resolve()))}",
                "",
            ]
        ),
        encoding="utf-8",
    )


def _require_local(request: Request) -> None:
    if request.client is None:
        raise HTTPException(status_code=403, detail="This manager is local-only.")
    try:
        client_ip = ip_address(request.client.host)
    except ValueError as exc:
        raise HTTPException(status_code=403, detail="This manager is local-only.") from exc
    if not client_ip.is_loopback:
        raise HTTPException(status_code=403, detail="This manager is local-only.")


def _validate_scrape_config(job_name: str, target: str, metrics_path: str) -> None:
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_-]{0,62}", job_name):
        raise ValueError("Job name must be 1-63 letters, digits, underscores, or hyphens.")

    if not metrics_path.startswith("/") or any(char in metrics_path for char in "\r\n"):
        raise ValueError("Metrics path must start with / and contain no line breaks.")

    if any(char.isspace() for char in target) or any(char in target for char in "/?#@"):
        raise ValueError("Target must be a host and port, such as 127.0.0.1:8080.")

    try:
        parsed_target = urlsplit(f"//{target}")
        port = parsed_target.port
    except ValueError as exc:
        raise ValueError("Target must be a valid host and port, such as 127.0.0.1:8080.") from exc

    if not parsed_target.hostname or port is None or not 1 <= port <= 65535:
        raise ValueError("Target must include a host and port, such as 127.0.0.1:8080.")

    try:
        ip_address(parsed_target.hostname)
    except ValueError:
        labels = parsed_target.hostname.rstrip(".").split(".")
        if not all(
            re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?", label)
            for label in labels
        ):
            raise ValueError("Target host must be a valid hostname or IP address.")


def _add_scrape_config(
    config_path: Path,
    job_name: str,
    target: str,
    metrics_path: str,
) -> None:
    _validate_scrape_config(job_name, target, metrics_path)
    text = config_path.read_text(encoding="utf-8")
    newline = "\r\n" if "\r\n" in text else "\n"

    empty_list = re.search(
        r"(?m)^scrape_configs:[ \t]*\[[ \t]*\][ \t]*(?:#.*)?$",
        text,
    )
    if empty_list:
        text = text[:empty_list.start()] + "scrape_configs:" + text[empty_list.end():]

    header = re.search(r"(?m)^scrape_configs:[ \t]*(?:#.*)?(?:\r?\n|$)", text)
    if header:
        section_start = header.end()
        section_end = len(text)
        cursor = section_start
        for line in text[section_start:].splitlines(keepends=True):
            if line.strip() and not line.lstrip().startswith("#") and not line[0].isspace():
                section_end = cursor
                break
            cursor += len(line)

        section = text[section_start:section_end]
        existing_names = {
            next(value for value in match.groups() if value is not None)
            for match in re.finditer(
                r"""(?m)^\s*-\s*job_name:\s*(?:"([^"]+)"|'([^']+)'|([A-Za-z0-9_.-]+))\s*(?:#.*)?$""",
                section,
            )
        }
        if job_name in existing_names:
            raise ValueError(f"A scrape job named '{job_name}' already exists.")

        prefix = text[:section_end]
        suffix = text[section_end:]
    else:
        if re.search(r"(?m)^scrape_configs:", text):
            raise ValueError("scrape_configs must be a YAML list, not an inline value.")
        prefix = text.rstrip()
        suffix = ""
        if prefix:
            prefix += newline + newline
        prefix += "scrape_configs:" + newline

    job_block = (
        f"  - job_name: {json.dumps(job_name)}{newline}"
        f"    metrics_path: {json.dumps(metrics_path)}{newline}"
        f"    static_configs:{newline}"
        f"      - targets: [{json.dumps(target)}]{newline}"
    )
    if prefix and not prefix.endswith(("\n", "\r")):
        prefix += newline
    updated = prefix + job_block + suffix

    temp_path = None
    try:
        with NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="",
            dir=config_path.parent,
            prefix=f".{config_path.name}.",
            suffix=".tmp",
            delete=False,
        ) as temp_file:
            temp_path = Path(temp_file.name)
            temp_file.write(updated)
        temp_path.replace(config_path)
    finally:
        if temp_path is not None and temp_path.exists():
            temp_path.unlink()


def _scrape_job_ranges(text: str) -> tuple[re.Match[str] | None, list[tuple[str, int, int]]]:
    header = re.search(r"(?m)^scrape_configs:[ \t]*(?:#.*)?(?:\r?\n|$)", text)
    if header is None:
        return None, []

    section_start = header.end()
    section_end = len(text)
    cursor = section_start
    jobs: list[tuple[str, int, int]] = []
    job_headers: list[tuple[str, int, int]] = []
    for line in text[section_start:].splitlines(keepends=True):
        if line.strip() and not line.lstrip().startswith("#") and not line[0].isspace():
            section_end = cursor
            break
        job_match = re.match(
            r"""(?P<indent>[ \t]*)-\s*job_name:\s*(?:"(?P<double>[^"]+)"|'(?P<single>[^']+)'|(?P<bare>[A-Za-z0-9_.-]+))\s*(?:#.*)?(?:\r?\n|$)""",
            line,
        )
        if job_match:
            name = next(
                value
                for value in (job_match.group("double"), job_match.group("single"), job_match.group("bare"))
                if value is not None
            )
            job_headers.append((name, cursor, len(job_match.group("indent"))))
        cursor += len(line)

    for index, (name, start, indent) in enumerate(job_headers):
        end = next(
            (
                later_start
                for _, later_start, later_indent in job_headers[index + 1 :]
                if later_indent == indent
            ),
            section_end,
        )
        jobs.append((name, start, end))
    return header, jobs


def _remove_scrape_config_from_text(text: str, job_name: str) -> tuple[str, bool]:
    header, jobs = _scrape_job_ranges(text)
    matching_jobs = [(start, end) for name, start, end in jobs if name == job_name]
    if header is None or not matching_jobs:
        return text, False

    updated = text
    for start, end in reversed(matching_jobs):
        updated = updated[:start] + updated[end:]

    if not any(name != job_name for name, _, _ in jobs):
        header_text = header.group()
        line_ending = (
            "\r\n" if header_text.endswith("\r\n") else "\n" if header_text.endswith("\n") else ""
        )
        header_line = header_text[: -len(line_ending)] if line_ending else header_text
        comment = re.search(r"[ \t]+(#.*)$", header_line)
        comment_suffix = f" {comment.group(1)}" if comment else ""
        header_replacement = f"scrape_configs: []{comment_suffix}{line_ending}"
        updated = (
            updated[: header.start()]
            + header_replacement
            + updated[header.end() :]
        )
    return updated, True


def _replace_scrape_config_target(text: str, job_name: str, target: str) -> str:
    _validate_scrape_config(job_name, target, "/metrics")
    _, jobs = _scrape_job_ranges(text)
    matching_jobs = [(start, end) for name, start, end in jobs if name == job_name]
    if len(matching_jobs) != 1:
        raise ValueError(f"Could not find one scrape job named '{job_name}'.")

    start, end = matching_jobs[0]
    block = text[start:end]
    target_lines = list(
        re.finditer(
            r"(?m)^(?P<prefix>[ \t]*-\s*targets:\s*)\[[^\]\r\n]*\](?P<suffix>[ \t]*(?:#.*)?)(?P<ending>\r?)$",
            block,
        )
    )
    if len(target_lines) != 1:
        raise ValueError(f"Could not update the target for scrape job '{job_name}'.")

    target_line = target_lines[0]
    replacement = (
        target_line.group("prefix")
        + f"[{json.dumps(target)}]"
        + target_line.group("suffix")
        + target_line.group("ending")
    )
    updated_block = (
        block[: target_line.start()]
        + replacement
        + block[target_line.end() :]
    )
    return text[:start] + updated_block + text[end:]


def _write_text_atomically(path: Path, text: str) -> None:
    temp_path = None
    try:
        with NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as temp_file:
            temp_path = Path(temp_file.name)
            temp_file.write(text)
        temp_path.replace(path)
    finally:
        if temp_path is not None and temp_path.exists():
            temp_path.unlink()


async def _port_is_open(port: int) -> bool:
    try:
        _, writer = await asyncio.wait_for(
            asyncio.open_connection(MANAGER_HOST, port),
            timeout=0.25,
        )
    except (OSError, asyncio.TimeoutError):
        return False
    writer.close()
    try:
        await writer.wait_closed()
    except OSError:
        pass
    return True


async def _start_prometheus() -> dict[str, str]:
    global _managed_prometheus
    if not PROMETHEUS_EXECUTABLE.is_file():
        raise HTTPException(
            status_code=503,
            detail=f"Prometheus executable not found: {PROMETHEUS_EXECUTABLE}",
        )
    if not PROMETHEUS_CONFIG_PATH.is_file():
        raise HTTPException(status_code=503, detail="prometheus.yml was not found.")
    if await _port_is_open(PROMETHEUS_PORT):
        raise HTTPException(
            status_code=409,
            detail=(
                "Port 9090 is already in use by a Prometheus instance started outside this "
                "manager. Stop it from its terminal once, then use this button."
            ),
        )

    command = [
        str(PROMETHEUS_EXECUTABLE),
        f"--config.file={PROMETHEUS_CONFIG_PATH}",
        f"--storage.tsdb.path={PROMETHEUS_STORAGE_PATH}",
        f"--web.listen-address={MANAGER_HOST}:{PROMETHEUS_PORT}",
    ]
    creation_flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    try:
        process = subprocess.Popen(
            command,
            cwd=str(PROMETHEUS_EXECUTABLE.parent),
            stdin=subprocess.DEVNULL,
            creationflags=creation_flags,
        )
    except OSError as exc:
        raise HTTPException(status_code=503, detail=f"Could not start Prometheus: {exc}") from exc

    _managed_prometheus = ManagedPrometheus(process=process)
    for _ in range(50):
        exit_code = process.poll()
        if exit_code is not None:
            _managed_prometheus = None
            raise HTTPException(
                status_code=503,
                detail=(
                    f"Prometheus exited during startup (code {exit_code}). "
                    "Check the manager terminal for details."
                ),
            )
        if await _port_is_open(PROMETHEUS_PORT):
            return {"status": "running", "message": "Prometheus started."}
        await asyncio.sleep(0.1)

    return {"status": "starting", "message": "Prometheus is still starting."}


async def _stop_managed_prometheus() -> None:
    global _managed_prometheus
    managed = _managed_prometheus
    if managed is None:
        return

    process = managed.process
    if process.poll() is not None:
        _managed_prometheus = None
        return

    try:
        ctrl_break_event = getattr(signal, "CTRL_BREAK_EVENT", None)
        if ctrl_break_event is not None:
            process.send_signal(ctrl_break_event)
        else:
            process.terminate()
    except (OSError, ValueError):
        process.terminate()

    try:
        await asyncio.to_thread(process.wait, timeout=10)
    except subprocess.TimeoutExpired:
        process.terminate()
        try:
            await asyncio.to_thread(process.wait, timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            await asyncio.to_thread(process.wait)
    _managed_prometheus = None


async def _prometheus_status() -> dict[str, str]:
    managed = _managed_prometheus
    if managed is not None:
        exit_code = managed.process.poll()
        if exit_code is None:
            state = "running" if await _port_is_open(PROMETHEUS_PORT) else "starting"
            detail = f"Managed by this dashboard on 127.0.0.1:{PROMETHEUS_PORT}."
        else:
            state = "stopped" if exit_code == 0 else "failed"
            detail = (
                "Prometheus is stopped."
                if exit_code == 0
                else f"Prometheus exited with code {exit_code}. Check the manager terminal."
            )
    elif await _port_is_open(PROMETHEUS_PORT):
        state = "external"
        detail = "Prometheus was started outside this dashboard; stop it manually to enable control here."
    else:
        state = "stopped"
        detail = "Prometheus is stopped. Use the button to start it."

    return {"status": state, "detail": detail}


async def _start_grafana() -> dict[str, str]:
    global _managed_grafana
    if not GRAFANA_EXECUTABLE.is_file():
        raise HTTPException(
            status_code=503,
            detail=f"Grafana executable not found: {GRAFANA_EXECUTABLE}",
        )
    if await _port_is_open(GRAFANA_PORT):
        raise HTTPException(
            status_code=409,
            detail=(
                f"Port {GRAFANA_PORT} is already in use by a Grafana instance started outside "
                "this manager."
            ),
        )

    try:
        _write_grafana_provisioning()
    except (OSError, ValueError) as exc:
        raise HTTPException(
            status_code=503,
            detail=f"Could not prepare Grafana provisioning: {exc}",
        ) from exc

    environment = os.environ.copy()
    environment["GF_SERVER_HTTP_ADDR"] = MANAGER_HOST
    environment["GF_SERVER_HTTP_PORT"] = str(GRAFANA_PORT)
    environment["GF_PATHS_DATA"] = str(GRAFANA_HOME / "data")
    environment["GF_PATHS_PROVISIONING"] = str(GRAFANA_PROVISIONING_PATH)
    command = [
        str(GRAFANA_EXECUTABLE),
        "server",
        f"--homepath={GRAFANA_HOME}",
    ]
    creation_flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    try:
        process = subprocess.Popen(
            command,
            cwd=str(GRAFANA_HOME),
            stdin=subprocess.DEVNULL,
            env=environment,
            creationflags=creation_flags,
        )
    except OSError as exc:
        raise HTTPException(status_code=503, detail=f"Could not start Grafana: {exc}") from exc

    _managed_grafana = ManagedGrafana(process=process)
    for _ in range(50):
        exit_code = process.poll()
        if exit_code is not None:
            _managed_grafana = None
            raise HTTPException(
                status_code=503,
                detail=(
                    f"Grafana exited during startup (code {exit_code}). "
                    "Check the manager terminal for details."
                ),
            )
        if await _port_is_open(GRAFANA_PORT):
            return {"status": "running", "message": "Grafana started."}
        await asyncio.sleep(0.1)

    return {"status": "starting", "message": "Grafana is still starting."}


async def _stop_managed_grafana() -> None:
    global _managed_grafana
    managed = _managed_grafana
    if managed is None:
        return

    process = managed.process
    if process.poll() is not None:
        _managed_grafana = None
        return

    try:
        ctrl_break_event = getattr(signal, "CTRL_BREAK_EVENT", None)
        if ctrl_break_event is not None:
            process.send_signal(ctrl_break_event)
        else:
            process.terminate()
    except (OSError, ValueError):
        process.terminate()

    try:
        await asyncio.to_thread(process.wait, timeout=10)
    except subprocess.TimeoutExpired:
        process.terminate()
        try:
            await asyncio.to_thread(process.wait, timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            await asyncio.to_thread(process.wait)
    _managed_grafana = None


async def _grafana_status() -> dict[str, str]:
    managed = _managed_grafana
    if managed is not None:
        exit_code = managed.process.poll()
        if exit_code is None:
            state = "running" if await _port_is_open(GRAFANA_PORT) else "starting"
            detail = f"Managed by this dashboard on 127.0.0.1:{GRAFANA_PORT}."
        else:
            state = "stopped" if exit_code == 0 else "failed"
            detail = (
                "Grafana is stopped."
                if exit_code == 0
                else f"Grafana exited with code {exit_code}. Check the manager terminal."
            )
    elif await _port_is_open(GRAFANA_PORT):
        state = "external"
        detail = "Grafana was started outside this dashboard; stop it from its terminal."
    else:
        state = "stopped"
        detail = (
            "Grafana is stopped. Use the button to start it."
            if GRAFANA_EXECUTABLE.is_file()
            else f"Grafana executable not found: {GRAFANA_EXECUTABLE}"
        )

    return {"status": state, "detail": detail}


async def _application_status(spec: ApplicationSpec) -> dict[str, object]:
    managed = _managed_applications.get(spec.app_id)
    if managed is not None and managed.process.poll() is None:
        state = "running" if await _port_is_open(spec.port) else "starting"
        detail = f"Listening on 127.0.0.1:{spec.port}"
    elif managed is not None and managed.process.returncode not in (0, None):
        state = "failed"
        detail = (
            f"The application process exited with code {managed.process.returncode}. "
            "Check the manager terminal for details."
        )
    elif await _port_is_open(spec.port):
        state = "external"
        detail = f"Port {spec.port} is used by a server started outside this manager."
    else:
        state = "stopped"
        detail = "Ready to start."

    try:
        dashboard_exists = _dashboard_path(spec).is_file()
    except ValueError as exc:
        dashboard_exists = False
        detail = f"Application folder is unavailable: {exc}"

    return {
        "id": spec.app_id,
        "name": spec.name,
        "description": spec.description,
        "port": spec.port,
        "app_directory": spec.app_directory,
        "entrypoint": spec.entrypoint,
        "dashboard_filename": spec.dashboard_filename,
        "status": state,
        "detail": detail,
        "scrape_job_name": spec.scrape_job_name,
        "dashboard_exists": dashboard_exists,
    }


@app.get("/", response_class=HTMLResponse)
def application_dashboard():
    return HTMLResponse(UI_PATH.read_text(encoding="utf-8"))


@app.post("/api/applications", status_code=201)
def register_application(payload: ApplicationInput, request: Request):
    _require_local(request)
    if not APPLICATION_ID_PATTERN.fullmatch(payload.app_id):
        raise HTTPException(
            status_code=400,
            detail="Application ID must use 1-63 letters, digits, underscores, or hyphens.",
        )
    app_directory = _validate_application_fields(
        payload.name,
        payload.description,
        payload.app_directory,
        payload.entrypoint,
        payload.port,
    )

    spec = ApplicationSpec(
        app_id=payload.app_id,
        name=payload.name.strip(),
        description=payload.description.strip(),
        port=payload.port,
        app_directory=app_directory.relative_to(WORKSPACE_ROOT.resolve()).as_posix(),
        entrypoint=payload.entrypoint,
        dashboard_filename=_dashboard_filename_for(app_directory),
    )
    with _registry_lock:
        if spec.app_id in APPLICATIONS:
            raise HTTPException(status_code=409, detail="An application with this ID already exists.")
        if any(existing.port == spec.port for existing in APPLICATIONS.values()):
            raise HTTPException(status_code=409, detail="Another registered application uses this port.")
        if any(existing.app_directory == spec.app_directory for existing in APPLICATIONS.values()):
            raise HTTPException(
                status_code=409,
                detail="Each application must use its own directory.",
            )
        updated_applications = {**APPLICATIONS, spec.app_id: spec}
        try:
            _write_applications(updated_applications)
        except OSError as exc:
            raise HTTPException(status_code=500, detail="Could not save the application registry.") from exc
        APPLICATIONS.clear()
        APPLICATIONS.update(updated_applications)

    return {
        "message": f"Added {spec.name}. Attach its Prometheus scrape config as the next step.",
        "application": {"id": spec.app_id, "name": spec.name},
    }


@app.put("/api/applications/{app_id}")
async def update_application(app_id: str, payload: ApplicationUpdate, request: Request):
    _require_local(request)
    async with _application_lock:
        return await _update_application(app_id, payload)


async def _update_application(app_id: str, payload: ApplicationUpdate):
    with _registry_lock:
        spec = APPLICATIONS.get(app_id)
        current_applications = dict(APPLICATIONS)
    if spec is None:
        raise HTTPException(status_code=404, detail="Unknown application.")

    app_directory = _validate_application_fields(
        payload.name,
        payload.description,
        payload.app_directory,
        payload.entrypoint,
        payload.port,
    )
    relative_directory = app_directory.relative_to(WORKSPACE_ROOT.resolve()).as_posix()
    updated_spec = replace(
        spec,
        name=payload.name.strip(),
        description=payload.description.strip(),
        port=payload.port,
        app_directory=relative_directory,
        entrypoint=payload.entrypoint,
        dashboard_filename=_dashboard_filename_for(app_directory),
    )
    other_applications = {
        other_id: other_spec
        for other_id, other_spec in current_applications.items()
        if other_id != app_id
    }
    if any(other.port == updated_spec.port for other in other_applications.values()):
        raise HTTPException(status_code=409, detail="Another registered application uses this port.")
    if any(other.app_directory == updated_spec.app_directory for other in other_applications.values()):
        raise HTTPException(status_code=409, detail="Each application must use its own directory.")

    runtime_changed = (
        updated_spec.port != spec.port
        or updated_spec.app_directory != spec.app_directory
        or updated_spec.entrypoint != spec.entrypoint
    )
    managed = _managed_applications.get(app_id)
    managed_running = managed is not None and managed.process.poll() is None
    if runtime_changed and not managed_running and await _port_is_open(spec.port):
        raise HTTPException(
            status_code=409,
            detail="This application was started outside the manager. Stop it manually before editing its runtime settings.",
        )
    if updated_spec.port != spec.port and await _port_is_open(updated_spec.port):
        raise HTTPException(
            status_code=409,
            detail=f"Port {updated_spec.port} is already in use.",
        )

    updated_prometheus_text = None
    if spec.scrape_job_name and updated_spec.port != spec.port:
        try:
            original_prometheus_text = PROMETHEUS_CONFIG_PATH.read_text(encoding="utf-8")
            updated_prometheus_text = _replace_scrape_config_target(
                original_prometheus_text,
                spec.scrape_job_name,
                f"{MANAGER_HOST}:{updated_spec.port}",
            )
        except (OSError, ValueError) as exc:
            raise HTTPException(
                status_code=500,
                detail=f"Could not update the scrape target for '{spec.scrape_job_name}': {exc}",
            ) from exc

    if runtime_changed and managed_running:
        try:
            await _stop_managed_application(managed)
        except subprocess.TimeoutExpired as exc:
            raise HTTPException(status_code=504, detail=f"{spec.name} did not stop in time.") from exc

    with _registry_lock:
        if APPLICATIONS.get(app_id) != spec:
            raise HTTPException(status_code=409, detail="Application changed while it was being edited.")
        updated_applications = {**APPLICATIONS, app_id: updated_spec}
        if any(
            other_id != app_id and other.port == updated_spec.port
            for other_id, other in APPLICATIONS.items()
        ):
            raise HTTPException(status_code=409, detail="Another registered application uses this port.")
        if any(
            other_id != app_id and other.app_directory == updated_spec.app_directory
            for other_id, other in APPLICATIONS.items()
        ):
            raise HTTPException(status_code=409, detail="Each application must use its own directory.")
        try:
            _write_applications(updated_applications)
        except OSError as exc:
            raise HTTPException(status_code=500, detail="Could not save the application registry.") from exc

        if updated_prometheus_text is not None:
            try:
                _write_text_atomically(PROMETHEUS_CONFIG_PATH, updated_prometheus_text)
            except OSError as exc:
                try:
                    _write_applications(APPLICATIONS)
                except OSError as rollback_exc:
                    raise HTTPException(
                        status_code=500,
                        detail=(
                            "Could not update prometheus.yml, and could not restore the application "
                            f"registry: {rollback_exc}"
                        ),
                    ) from exc
                raise HTTPException(status_code=500, detail="Could not update prometheus.yml.") from exc

        APPLICATIONS.clear()
        APPLICATIONS.update(updated_applications)

    if runtime_changed:
        _managed_applications.pop(app_id, None)

    if (
        updated_spec.app_directory != spec.app_directory
        or updated_spec.dashboard_filename != spec.dashboard_filename
    ):
        try:
            _write_grafana_provisioning()
        except (OSError, ValueError) as exc:
            raise HTTPException(
                status_code=500,
                detail=f"Updated {updated_spec.name}, but could not refresh its Grafana dashboard: {exc}",
            ) from exc

    message = f"Updated {updated_spec.name}."
    if updated_prometheus_text is not None:
        message += " Restart Prometheus to apply the updated scrape target."
    if runtime_changed:
        message += " Start the application again to use the updated runtime settings."
    return {"message": message, "application": {"id": app_id, "name": updated_spec.name}}


@app.get("/api/applications")
async def list_applications(request: Request):
    _require_local(request)
    with _registry_lock:
        applications = list(APPLICATIONS.values())
    return [await _application_status(spec) for spec in applications]


@app.get("/api/prometheus/status")
async def get_prometheus_status(request: Request):
    _require_local(request)
    return await _prometheus_status()


@app.get("/api/grafana/status")
async def get_grafana_status(request: Request):
    _require_local(request)
    return await _grafana_status()


@app.post("/api/grafana/start")
async def start_grafana(request: Request):
    _require_local(request)
    async with _grafana_lock:
        managed = _managed_grafana
        if managed is not None and managed.process.poll() is None:
            raise HTTPException(status_code=409, detail="Grafana is already running or starting.")
        return await _start_grafana()


@app.post("/api/grafana/stop")
async def stop_grafana(request: Request):
    _require_local(request)
    async with _grafana_lock:
        managed = _managed_grafana
        if managed is None or managed.process.poll() is not None:
            if await _port_is_open(GRAFANA_PORT):
                raise HTTPException(
                    status_code=409,
                    detail="Grafana was started outside this manager; stop it from its terminal.",
                )
            return {"status": "stopped", "message": "Grafana is already stopped."}

        await _stop_managed_grafana()

    return {"status": "stopped", "message": "Grafana stopped."}


@app.post("/api/prometheus/restart")
async def restart_prometheus(request: Request):
    global _managed_prometheus
    _require_local(request)

    async with _prometheus_lock:
        managed = _managed_prometheus
        was_running = managed is not None and managed.process.poll() is None
        if was_running:
            await _stop_managed_prometheus()
        elif await _port_is_open(PROMETHEUS_PORT):
            raise HTTPException(
                status_code=409,
                detail=(
                    "Prometheus is running outside this dashboard. Stop it from its terminal "
                    "once, then use this button to start and manage it here."
                ),
            )

        result = await _start_prometheus()
        if was_running and result["status"] == "running":
            result["message"] = "Prometheus restarted."
        return result


@app.post("/api/applications/{app_id}/start")
async def start_application(app_id: str, request: Request):
    _require_local(request)
    spec = APPLICATIONS.get(app_id)
    if spec is None:
        raise HTTPException(status_code=404, detail="Unknown application.")

    async with _application_lock:
        managed = _managed_applications.get(app_id)
        if managed is not None and managed.process.poll() is None:
            raise HTTPException(status_code=409, detail=f"{spec.name} is already running.")
        if await _port_is_open(spec.port):
            raise HTTPException(
                status_code=409,
                detail=f"Port {spec.port} is already in use. Stop that server manually first.",
            )
        try:
            app_directory = _resolve_application_directory(spec.app_directory)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        command = [
            sys.executable,
            "-m",
            "uvicorn",
            spec.entrypoint,
            "--host",
            MANAGER_HOST,
            "--port",
            str(spec.port),
            "--app-dir",
            str(app_directory),
        ]
        creation_flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        try:
            process = subprocess.Popen(
                command,
                cwd=str(app_directory),
                stdin=subprocess.DEVNULL,
                creationflags=creation_flags,
            )
        except OSError as exc:
            raise HTTPException(status_code=503, detail=f"Could not start {spec.name}: {exc}") from exc
        managed = ManagedApplication(process=process)
        _managed_applications[app_id] = managed

        for _ in range(20):
            exit_code = process.poll()
            if exit_code is not None:
                raise HTTPException(
                    status_code=503,
                    detail=f"{spec.name} exited during startup with code {exit_code}. Check the manager terminal.",
                )
            if await _port_is_open(spec.port):
                return {"status": "running", "message": f"{spec.name} started on port {spec.port}."}
            await asyncio.sleep(0.1)

    return {"status": "starting", "message": f"Starting {spec.name} on port {spec.port}."}


@app.post("/api/applications/{app_id}/stop")
async def stop_application(app_id: str, request: Request):
    _require_local(request)
    spec = APPLICATIONS.get(app_id)
    if spec is None:
        raise HTTPException(status_code=404, detail="Unknown application.")

    async with _application_lock:
        managed = _managed_applications.get(app_id)
        if managed is None or managed.process.poll() is not None:
            if await _port_is_open(spec.port):
                raise HTTPException(
                    status_code=409,
                    detail="This server was started outside the manager; stop it from its terminal.",
                )
            return {"status": "stopped", "message": f"{spec.name} is already stopped."}

        try:
            await _stop_managed_application(managed)
        except subprocess.TimeoutExpired as exc:
            raise HTTPException(status_code=504, detail=f"{spec.name} did not stop in time.") from exc
        _managed_applications.pop(app_id, None)

    return {"status": "stopped", "message": f"{spec.name} stopped."}


@app.delete("/api/applications/{app_id}")
async def delete_application(app_id: str, request: Request):
    _require_local(request)
    async with _application_lock:
        with _registry_lock:
            spec = APPLICATIONS.get(app_id)
        if spec is None:
            raise HTTPException(status_code=404, detail="Unknown application.")

        managed = _managed_applications.get(app_id)
        managed_running = managed is not None and managed.process.poll() is None
        if not managed_running and await _port_is_open(spec.port):
            raise HTTPException(
                status_code=409,
                detail="This application was started outside the manager. Stop it manually before deleting it.",
            )

        original_prometheus_text = None
        updated_prometheus_text = None
        scrape_job_removed = False
        if spec.scrape_job_name:
            try:
                original_prometheus_text = PROMETHEUS_CONFIG_PATH.read_text(encoding="utf-8")
                updated_prometheus_text, scrape_job_removed = _remove_scrape_config_from_text(
                    original_prometheus_text,
                    spec.scrape_job_name,
                )
            except OSError as exc:
                raise HTTPException(
                    status_code=500,
                    detail=f"Could not read prometheus.yml before removing '{spec.scrape_job_name}'.",
                ) from exc

        if managed_running:
            try:
                await _stop_managed_application(managed)
            except subprocess.TimeoutExpired as exc:
                raise HTTPException(status_code=504, detail=f"{spec.name} did not stop in time.") from exc

        with _registry_lock:
            if APPLICATIONS.get(app_id) != spec:
                raise HTTPException(status_code=409, detail="Application changed while it was being deleted.")
            updated_applications = {
                registered_id: registered_spec
                for registered_id, registered_spec in APPLICATIONS.items()
                if registered_id != app_id
            }
            try:
                _write_applications(updated_applications)
            except OSError as exc:
                raise HTTPException(status_code=500, detail="Could not save the application registry.") from exc

            if (
                spec.scrape_job_name
                and scrape_job_removed
                and updated_prometheus_text is not None
            ):
                try:
                    _write_text_atomically(PROMETHEUS_CONFIG_PATH, updated_prometheus_text)
                except OSError as exc:
                    try:
                        _write_applications(APPLICATIONS)
                    except OSError as rollback_exc:
                        raise HTTPException(
                            status_code=500,
                            detail=(
                                "Could not update prometheus.yml, and could not restore the application "
                                f"registry: {rollback_exc}"
                            ),
                        ) from exc
                    raise HTTPException(status_code=500, detail="Could not update prometheus.yml.") from exc

            APPLICATIONS.clear()
            APPLICATIONS.update(updated_applications)

        _managed_applications.pop(app_id, None)
        try:
            _remove_provisioned_dashboard(app_id)
        except (OSError, ValueError) as exc:
            raise HTTPException(
                status_code=500,
                detail=f"Deleted {spec.name}, but could not remove its provisioned dashboard: {exc}",
            ) from exc

    message = f"Deleted {spec.name}; its application files were kept."
    if scrape_job_removed:
        message += " Restart Prometheus to apply the removed scrape job."
    elif spec.scrape_job_name:
        message += f" Scrape job '{spec.scrape_job_name}' was not found in prometheus.yml."
    return {
        "status": "deleted",
        "message": message,
        "restart_required": scrape_job_removed,
    }


async def _stop_managed_application(managed: ManagedApplication) -> None:
    process = managed.process
    if process.poll() is not None:
        return

    try:
        ctrl_break_event = getattr(signal, "CTRL_BREAK_EVENT", None)
        if ctrl_break_event is not None:
            process.send_signal(ctrl_break_event)
        else:
            process.terminate()
    except (OSError, ValueError):
        process.terminate()

    try:
        await asyncio.to_thread(process.wait, timeout=10)
    except subprocess.TimeoutExpired:
        process.kill()
        await asyncio.to_thread(process.wait)


@app.post("/api/scrape-configs", status_code=201)
def create_scrape_config(payload: ScrapeConfigInput, request: Request):
    _require_local(request)
    try:
        _add_scrape_config(
            PROMETHEUS_CONFIG_PATH,
            payload.job_name,
            payload.target,
            payload.metrics_path,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except OSError as exc:
        raise HTTPException(status_code=500, detail="Could not update prometheus.yml.") from exc

    return {
        "message": f"Added scrape job '{payload.job_name}'. Restart Prometheus to apply it.",
        "restart_required": True,
    }


@app.post("/api/applications/{app_id}/scrape-config", status_code=201)
def attach_application_scrape_config(
    app_id: str,
    payload: ApplicationScrapeConfigInput,
    request: Request,
):
    _require_local(request)
    spec = APPLICATIONS.get(app_id)
    if spec is None:
        raise HTTPException(status_code=404, detail="Unknown application.")
    if spec.scrape_job_name:
        raise HTTPException(
            status_code=409,
            detail=f"Scrape job '{spec.scrape_job_name}' is already attached to this application.",
        )

    try:
        _add_scrape_config(
            PROMETHEUS_CONFIG_PATH,
            payload.job_name,
            f"{MANAGER_HOST}:{spec.port}",
            payload.metrics_path,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except OSError as exc:
        raise HTTPException(status_code=500, detail="Could not update prometheus.yml.") from exc

    updated_spec = replace(spec, scrape_job_name=payload.job_name)
    with _registry_lock:
        updated_applications = {**APPLICATIONS, app_id: updated_spec}
        try:
            _write_applications(updated_applications)
        except OSError as exc:
            raise HTTPException(
                status_code=500,
                detail=(
                    f"Scrape job '{payload.job_name}' was added to prometheus.yml, "
                    "but the application registry could not be updated."
                ),
            ) from exc
        APPLICATIONS.clear()
        APPLICATIONS.update(updated_applications)

    return {
        "message": f"Attached scrape job '{payload.job_name}'. Restart Prometheus to apply it.",
        "restart_required": True,
    }


@app.post("/api/applications/{app_id}/dashboard", status_code=201)
def add_or_update_application_dashboard(
    app_id: str,
    payload: DashboardJsonInput,
    request: Request,
):
    _require_local(request)
    spec = APPLICATIONS.get(app_id)
    if spec is None:
        raise HTTPException(status_code=404, detail="Unknown application.")
    if len(payload.content.encode("utf-8")) > MAX_DASHBOARD_SIZE:
        raise HTTPException(status_code=413, detail="Dashboard JSON must be 5 MB or smaller.")
    try:
        dashboard = json.loads(payload.content)
    except json.JSONDecodeError as exc:
        raise HTTPException(status_code=400, detail="Dashboard content must be valid JSON.") from exc
    dashboard_model = dashboard.get("dashboard", dashboard) if isinstance(dashboard, dict) else None
    if (
        not isinstance(dashboard_model, dict)
        or not isinstance(dashboard_model.get("title"), str)
        or not dashboard_model["title"].strip()
        or not isinstance(dashboard_model.get("panels"), list)
    ):
        raise HTTPException(
            status_code=400,
            detail="Dashboard JSON must contain a title and a panels array.",
        )
    try:
        dashboard_path = _dashboard_path(spec)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    dashboard_already_exists = dashboard_path.is_file()
    temp_path = None
    try:
        with NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="",
            dir=dashboard_path.parent,
            prefix=f".{dashboard_path.name}.",
            suffix=".tmp",
            delete=False,
        ) as temp_file:
            temp_path = Path(temp_file.name)
            json.dump(dashboard, temp_file, indent=2)
            temp_file.write("\n")
        temp_path.replace(dashboard_path)
    except OSError as exc:
        raise HTTPException(
            status_code=500,
            detail=f"Could not write {spec.app_directory}/{dashboard_path.name}: {exc}",
        ) from exc
    finally:
        if temp_path is not None and temp_path.exists():
            temp_path.unlink()

    try:
        _write_grafana_provisioning()
    except (OSError, ValueError) as exc:
        raise HTTPException(
            status_code=500,
            detail=(
                f"Saved {spec.app_directory}/{dashboard_path.name}, but could not update "
                f"Grafana provisioning: {exc}"
            ),
        ) from exc

    action = "Updated" if dashboard_already_exists else "Added"
    return {
        "message": (
            f"{action} {spec.app_directory}/{dashboard_path.name}. "
            "Grafana will load it automatically while running or on its next start."
        ),
        "dashboard_exists": True,
    }

