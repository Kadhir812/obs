import asyncio
import json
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
_application_lock = asyncio.Lock()
_registry_lock = RLock()
_prometheus_lock = asyncio.Lock()


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncGenerator[None, None]:
    yield
    for managed in list(_managed_applications.values()):
        await _stop_managed_application(managed)
    _managed_applications.clear()
    if _managed_prometheus is not None:
        await _stop_managed_prometheus()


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
    if not payload.name.strip() or len(payload.name) > 100:
        raise HTTPException(status_code=400, detail="Application name must be 1-100 characters.")
    if len(payload.description) > 300:
        raise HTTPException(status_code=400, detail="Description must be 300 characters or fewer.")
    if not 1 <= payload.port <= 65535 or payload.port in (8000, PROMETHEUS_PORT):
        raise HTTPException(
            status_code=400,
            detail="Choose a port from 1-65535 other than the manager or Prometheus port.",
        )
    if not ENTRYPOINT_PATTERN.fullmatch(payload.entrypoint):
        raise HTTPException(
            status_code=400,
            detail="Entrypoint must be a Python ASGI import path, such as main:app.",
        )
    try:
        app_directory = _resolve_application_directory(payload.app_directory)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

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
            detail=f"Could not write {spec.app_directory}/{dashboard_path.name}.",
        ) from exc
    finally:
        if temp_path is not None and temp_path.exists():
            temp_path.unlink()

    action = "Updated" if dashboard_already_exists else "Added"
    return {
        "message": (
            f"{action} {spec.app_directory}/{dashboard_path.name}. "
            "Import it in Grafana to apply it."
        ),
        "dashboard_exists": True,
    }

