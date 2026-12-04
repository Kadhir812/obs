import json
import tempfile
import subprocess
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

import manager as manager_app
from manager import ApplicationSpec, _add_scrape_config


class FakeProcess:
    def __init__(self, returncode=None):
        self.returncode = returncode
        self.signals = []

    def poll(self):
        return self.returncode

    def send_signal(self, signal_value):
        self.signals.append(signal_value)
        self.returncode = 0

    def terminate(self):
        self.returncode = 0

    def kill(self):
        self.returncode = 0

    def wait(self, timeout=None):
        if self.returncode is None:
            raise subprocess.TimeoutExpired("application", timeout)
        return self.returncode


def application_spec(directory="services/billing", job_name=None):
    return ApplicationSpec(
        app_id="billing",
        name="Billing API",
        description="Billing metrics",
        port=8051,
        app_directory=directory,
        entrypoint="main:app",
        scrape_job_name=job_name,
    )


class AddScrapeConfigTests(unittest.TestCase):
    def test_appends_job_and_preserves_existing_config(self):
        with tempfile.TemporaryDirectory() as directory:
            config_path = Path(directory) / "prometheus.yml"
            original = (
                'global:\n  scrape_interval: 5s\n\n'
                'scrape_configs:\n'
                '  - job_name: "existing"\n'
                '    static_configs:\n'
                '      - targets: ["127.0.0.1:8001"]\n'
                '\nexternal_labels:\n  env: "dev"\n'
            )
            config_path.write_text(original, encoding="utf-8")

            _add_scrape_config(config_path, "billing", "127.0.0.1:8051", "/metrics")

            updated = config_path.read_text(encoding="utf-8")
            self.assertIn('job_name: "existing"', updated)
            self.assertIn('job_name: "billing"', updated)
            self.assertIn('targets: ["127.0.0.1:8051"]', updated)
            self.assertIn('external_labels:\n  env: "dev"', updated)
            self.assertLess(updated.index('job_name: "billing"'), updated.index("external_labels:"))

    def test_rejects_duplicate_job_without_changing_file(self):
        with tempfile.TemporaryDirectory() as directory:
            config_path = Path(directory) / "prometheus.yml"
            original = 'scrape_configs:\n  - job_name: "billing"\n    static_configs:\n      - targets: ["localhost:8051"]\n'
            config_path.write_text(original, encoding="utf-8")

            with self.assertRaisesRegex(ValueError, "already exists"):
                _add_scrape_config(config_path, "billing", "localhost:8052", "/metrics")

            self.assertEqual(config_path.read_text(encoding="utf-8"), original)

    def test_creates_scrape_configs_when_missing(self):
        with tempfile.TemporaryDirectory() as directory:
            config_path = Path(directory) / "prometheus.yml"
            config_path.write_text("global:\n  scrape_interval: 5s\n", encoding="utf-8")

            _add_scrape_config(config_path, "billing", "localhost:8051", "/metrics")

            updated = config_path.read_text(encoding="utf-8")
            self.assertIn("scrape_configs:\n", updated)
            self.assertIn('job_name: "billing"', updated)

    def test_rejects_target_with_path(self):
        with tempfile.TemporaryDirectory() as directory:
            config_path = Path(directory) / "prometheus.yml"
            config_path.write_text("scrape_configs:\n", encoding="utf-8")

            with self.assertRaisesRegex(ValueError, "host and port"):
                _add_scrape_config(config_path, "billing", "localhost:8051/metrics", "/metrics")

    def test_removes_scrape_job_without_touching_other_jobs(self):
        original = (
            "scrape_configs:\r\n"
            '  - job_name: "billing"\r\n'
            '    metrics_path: "/metrics"\r\n'
            '    static_configs:\r\n'
            '      - targets: ["127.0.0.1:8051"]\r\n'
            '  - job_name: "other"\r\n'
            '    static_configs:\r\n'
            '      - targets: ["127.0.0.1:8052"]\r\n'
        )

        updated, removed = manager_app._remove_scrape_config_from_text(original, "billing")

        self.assertTrue(removed)
        self.assertNotIn('job_name: "billing"', updated)
        self.assertIn('job_name: "other"', updated)
        self.assertIn('targets: ["127.0.0.1:8052"]', updated)

    def test_removing_last_scrape_job_leaves_an_empty_list(self):
        original = (
            'scrape_configs:\n'
            '  - job_name: "billing"\n'
            '    static_configs:\n'
            '      - targets: ["127.0.0.1:8051"]\n'
        )

        updated, removed = manager_app._remove_scrape_config_from_text(original, "billing")

        self.assertTrue(removed)
        self.assertIn("scrape_configs: []", updated)
        self.assertNotIn('job_name: "billing"', updated)

    def test_replaces_scrape_target_and_preserves_other_job_settings(self):
        original = (
            'scrape_configs:\n'
            '  - job_name: "billing"\n'
            '    metrics_path: "/custom-metrics"\n'
            '    static_configs:\n'
            '      - targets: ["127.0.0.1:8051"]\n'
        )

        updated = manager_app._replace_scrape_config_target(
            original,
            "billing",
            "127.0.0.1:8052",
        )

        self.assertIn('metrics_path: "/custom-metrics"', updated)
        self.assertIn('targets: ["127.0.0.1:8052"]', updated)
        self.assertNotIn("8051", updated)


class ApplicationManagerTests(unittest.TestCase):
    def test_ui_shows_add_application_and_per_app_workflow(self):
        client = TestClient(manager_app.app, client=("127.0.0.1", 12345))
        response = client.get("/")

        self.assertEqual(response.status_code, 200)
        self.assertIn("+ Add application", response.text)
        self.assertIn('remove.textContent = "Delete"', response.text)
        self.assertIn('edit.textContent = "Edit"', response.text)
        self.assertIn("Add scrape config", response.text)
        self.assertIn('application.dashboard_exists ? "Update JSON" : "Add JSON"', response.text)
        self.assertIn("Register application", response.text)

    def test_new_registry_starts_empty(self):
        client = TestClient(manager_app.app, client=("127.0.0.1", 12345))

        with patch.object(manager_app, "APPLICATIONS", {}):
            response = client.get("/api/applications")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), [])

    def test_registers_and_persists_application(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "services" / "billing").mkdir(parents=True)
            registry_path = root / "applications.json"
            client = TestClient(manager_app.app, client=("127.0.0.1", 12345))
            payload = {
                "app_id": "billing",
                "name": "Billing API",
                "description": "Billing metrics",
                "app_directory": "services/billing",
                "entrypoint": "main:app",
                "port": 8051,
            }

            with (
                patch.object(manager_app, "WORKSPACE_ROOT", root),
                patch.object(manager_app, "APPLICATIONS_CONFIG_PATH", registry_path),
                patch.object(manager_app, "APPLICATIONS", {}),
            ):
                response = client.post("/api/applications", json=payload)

            self.assertEqual(response.status_code, 201)
            self.assertIn("scrape config as the next step", response.json()["message"])
            records = json.loads(registry_path.read_text(encoding="utf-8"))
            self.assertEqual(records[0]["entrypoint"], "main:app")
            self.assertEqual(records[0]["app_directory"], "services/billing")

    def test_updates_application_and_attached_scrape_target(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "services" / "billing").mkdir(parents=True)
            registry_path = root / "applications.json"
            config_path = root / "prometheus.yml"
            config_path.write_text(
                'scrape_configs:\n'
                '  - job_name: "billing"\n'
                '    metrics_path: "/custom-metrics"\n'
                '    static_configs:\n'
                '      - targets: ["127.0.0.1:8051"]\n',
                encoding="utf-8",
            )
            process = FakeProcess()
            client = TestClient(manager_app.app, client=("127.0.0.1", 12345))
            payload = {
                "name": "Billing API v2",
                "description": "Updated billing metrics",
                "app_directory": "services/billing",
                "entrypoint": "main:app",
                "port": 8052,
            }

            with (
                patch.object(manager_app, "WORKSPACE_ROOT", root),
                patch.object(manager_app, "APPLICATIONS_CONFIG_PATH", registry_path),
                patch.object(manager_app, "PROMETHEUS_CONFIG_PATH", config_path),
                patch.object(manager_app, "APPLICATIONS", {"billing": application_spec(job_name="billing")}),
                patch.object(
                    manager_app,
                    "_managed_applications",
                    {"billing": manager_app.ManagedApplication(process=process)},
                ),
                patch.object(manager_app, "_port_is_open", new=AsyncMock(return_value=False)),
            ):
                response = client.put("/api/applications/billing", json=payload)

                records = json.loads(registry_path.read_text(encoding="utf-8"))
                updated_config = config_path.read_text(encoding="utf-8")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(records[0]["name"], "Billing API v2")
        self.assertEqual(records[0]["port"], 8052)
        self.assertIn('metrics_path: "/custom-metrics"', updated_config)
        self.assertIn('targets: ["127.0.0.1:8052"]', updated_config)
        self.assertEqual(process.returncode, 0)
        self.assertIn("Restart Prometheus", response.json()["message"])
        self.assertIn("Start the application again", response.json()["message"])

    def test_delete_stops_unregisters_and_keeps_app_files(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            app_directory = root / "services" / "billing"
            app_directory.mkdir(parents=True)
            source_file = app_directory / "main.py"
            source_file.write_text("app = None\n", encoding="utf-8")
            registry_path = root / "applications.json"
            config_path = root / "prometheus.yml"
            config_path.write_text(
                'scrape_configs:\n'
                '  - job_name: "billing"\n'
                '    static_configs:\n'
                '      - targets: ["127.0.0.1:8051"]\n'
                '  - job_name: "other"\n'
                '    static_configs:\n'
                '      - targets: ["127.0.0.1:8052"]\n',
                encoding="utf-8",
            )
            provisioning_path = root / "grafana-provisioning"
            provisioned_dashboard = provisioning_path / "files" / "billing.json"
            provisioned_dashboard.parent.mkdir(parents=True)
            provisioned_dashboard.write_text("{}", encoding="utf-8")
            process = FakeProcess()
            client = TestClient(manager_app.app, client=("127.0.0.1", 12345))

            with (
                patch.object(manager_app, "WORKSPACE_ROOT", root),
                patch.object(manager_app, "APPLICATIONS_CONFIG_PATH", registry_path),
                patch.object(manager_app, "PROMETHEUS_CONFIG_PATH", config_path),
                patch.object(manager_app, "GRAFANA_PROVISIONING_PATH", provisioning_path),
                patch.object(manager_app, "APPLICATIONS", {"billing": application_spec(job_name="billing")}),
                patch.object(
                    manager_app,
                    "_managed_applications",
                    {"billing": manager_app.ManagedApplication(process=process)},
                ),
            ):
                response = client.delete("/api/applications/billing")
                remaining_apps = json.loads(registry_path.read_text(encoding="utf-8"))
                updated_config = config_path.read_text(encoding="utf-8")

            self.assertEqual(response.status_code, 200)
            self.assertEqual(remaining_apps, [])
            self.assertNotIn('job_name: "billing"', updated_config)
            self.assertIn('job_name: "other"', updated_config)
            self.assertFalse(provisioned_dashboard.exists())
            self.assertTrue(source_file.is_file())
            self.assertEqual(process.returncode, 0)
            self.assertTrue(response.json()["restart_required"])
            self.assertIn("Restart Prometheus", response.json()["message"])

    def test_delete_rejects_an_application_started_externally(self):
        client = TestClient(manager_app.app, client=("127.0.0.1", 12345))

        with (
            patch.object(manager_app, "APPLICATIONS", {"billing": application_spec()}),
            patch.object(manager_app, "_managed_applications", {}),
            patch.object(manager_app, "_port_is_open", new=AsyncMock(return_value=True)),
        ):
            response = client.delete("/api/applications/billing")

        self.assertEqual(response.status_code, 409)
        self.assertIn("Stop it manually", response.json()["detail"])

    def test_registration_rejects_directory_traversal(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "workspace"
            root.mkdir()
            client = TestClient(manager_app.app, client=("127.0.0.1", 12345))
            payload = {
                "app_id": "billing",
                "name": "Billing API",
                "app_directory": "..",
                "entrypoint": "main:app",
                "port": 8051,
            }
            with patch.object(manager_app, "WORKSPACE_ROOT", root):
                response = client.post("/api/applications", json=payload)

        self.assertEqual(response.status_code, 400)
        self.assertIn("inside the workspace", response.json()["detail"])

    def test_start_and_stop_run_registered_asgi_application(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "services" / "billing").mkdir(parents=True)
            client = TestClient(manager_app.app, client=("127.0.0.1", 12345))
            process = FakeProcess()
            port_check = AsyncMock(side_effect=[False, True])
            with (
                patch.object(manager_app, "WORKSPACE_ROOT", root),
                patch.object(manager_app, "APPLICATIONS", {"billing": application_spec()}),
                patch.object(manager_app, "_port_is_open", new=port_check),
                patch("manager.subprocess.Popen", return_value=process) as start_process,
            ):
                start_response = client.post("/api/applications/billing/start")
                stop_response = client.post("/api/applications/billing/stop")

            self.assertEqual(start_response.status_code, 200)
            self.assertEqual(stop_response.status_code, 200)
            command = start_process.call_args.args[0]
            self.assertEqual(command[3], "main:app")
            self.assertEqual(command[command.index("--port") + 1], "8051")
            self.assertEqual(process.returncode, 0)

    def test_attach_scrape_config_links_job_to_application(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "services" / "billing").mkdir(parents=True)
            config_path = root / "prometheus.yml"
            config_path.write_text("scrape_configs: []\n", encoding="utf-8")
            registry_path = root / "applications.json"
            client = TestClient(manager_app.app, client=("127.0.0.1", 12345))
            with (
                patch.object(manager_app, "APPLICATIONS", {"billing": application_spec()}),
                patch.object(manager_app, "PROMETHEUS_CONFIG_PATH", config_path),
                patch.object(manager_app, "APPLICATIONS_CONFIG_PATH", registry_path),
                patch.object(manager_app, "WORKSPACE_ROOT", root),
            ):
                response = client.post(
                    "/api/applications/billing/scrape-config",
                    json={"job_name": "billing", "metrics_path": "/metrics"},
                )
                config = config_path.read_text(encoding="utf-8")
                saved_apps = json.loads(registry_path.read_text(encoding="utf-8"))

            self.assertEqual(response.status_code, 201)
            self.assertTrue(response.json()["restart_required"])
            self.assertIn('job_name: "billing"', config)
            self.assertEqual(saved_apps[0]["scrape_job_name"], "billing")

    def test_dashboard_upload_creates_then_updates_per_app_json(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            app_directory = root / "services" / "billing"
            app_directory.mkdir(parents=True)
            dashboard_path = app_directory / "dashboard.json"
            client = TestClient(manager_app.app, client=("127.0.0.1", 12345))
            payload = {"content": json.dumps({"title": "Billing", "panels": []})}
            with (
                patch.object(manager_app, "APPLICATIONS", {"billing": application_spec()}),
                patch.object(manager_app, "WORKSPACE_ROOT", root),
                patch.object(manager_app, "GRAFANA_PROVISIONING_PATH", root / "grafana-provisioning"),
            ):
                add_response = client.post("/api/applications/billing/dashboard", json=payload)
                update_response = client.post(
                    "/api/applications/billing/dashboard",
                    json={"content": json.dumps({"title": "Billing updated", "panels": [{"id": 1}]})},
                )
                listed_apps = client.get("/api/applications").json()

            self.assertEqual(add_response.status_code, 201)
            self.assertIn("Added", add_response.json()["message"])
            self.assertEqual(update_response.status_code, 201)
            self.assertIn("Updated", update_response.json()["message"])
            self.assertIn("automatically", update_response.json()["message"])
            self.assertEqual(json.loads(dashboard_path.read_text(encoding="utf-8"))["title"], "Billing updated")
            provisioned_dashboard = json.loads(
                (root / "grafana-provisioning" / "files" / "billing.json").read_text(encoding="utf-8")
            )
            self.assertEqual(provisioned_dashboard["title"], "Billing updated")
            self.assertTrue(listed_apps[0]["dashboard_exists"])

    def test_dashboard_upload_reports_filesystem_write_error(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "services" / "billing").mkdir(parents=True)
            client = TestClient(manager_app.app, client=("127.0.0.1", 12345))
            with (
                patch.object(manager_app, "APPLICATIONS", {"billing": application_spec()}),
                patch.object(manager_app, "WORKSPACE_ROOT", root),
                patch.object(manager_app, "NamedTemporaryFile", side_effect=PermissionError("Access denied")),
            ):
                response = client.post(
                    "/api/applications/billing/dashboard",
                    json={"content": json.dumps({"title": "Billing", "panels": []})},
                )

        self.assertEqual(response.status_code, 500)
        self.assertIn("Could not write services/billing/dashboard.json", response.json()["detail"])
        self.assertIn("Access denied", response.json()["detail"])

    def test_dashboard_rejects_invalid_json_and_missing_panels(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "services" / "billing").mkdir(parents=True)
            client = TestClient(manager_app.app, client=("127.0.0.1", 12345))
            with (
                patch.object(manager_app, "APPLICATIONS", {"billing": application_spec()}),
                patch.object(manager_app, "WORKSPACE_ROOT", root),
            ):
                invalid_json = client.post(
                    "/api/applications/billing/dashboard",
                    json={"content": "{not json"},
                )
                invalid_shape = client.post(
                    "/api/applications/billing/dashboard",
                    json={"content": json.dumps({"title": "No panels"})},
                )

        self.assertEqual(invalid_json.status_code, 400)
        self.assertEqual(invalid_shape.status_code, 400)

    def test_only_local_clients_can_register_applications(self):
        client = TestClient(manager_app.app, client=("192.0.2.10", 12345))

        response = client.get("/api/applications")

        self.assertEqual(response.status_code, 403)


class PrometheusControlTests(unittest.TestCase):
    def test_prometheus_status_reports_external_instance(self):
        client = TestClient(manager_app.app, client=("127.0.0.1", 12345))

        with (
            patch.object(manager_app, "_managed_prometheus", None),
            patch.object(manager_app, "_port_is_open", new=AsyncMock(return_value=True)),
        ):
            response = client.get("/api/prometheus/status")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "external")

    def test_restart_restarts_manager_owned_prometheus(self):
        old_process = FakeProcess()
        new_process = FakeProcess()
        client = TestClient(manager_app.app, client=("127.0.0.1", 12345))

        with tempfile.TemporaryDirectory() as directory:
            executable = Path(directory) / "prometheus.exe"
            executable.touch()
            with (
                patch.object(manager_app, "PROMETHEUS_EXECUTABLE", executable),
                patch.object(
                    manager_app,
                    "_managed_prometheus",
                    manager_app.ManagedPrometheus(process=old_process),
                ),
                patch.object(manager_app, "_port_is_open", new=AsyncMock(side_effect=[False, True])),
                patch("manager.subprocess.Popen", return_value=new_process) as process_start,
            ):
                response = client.post("/api/prometheus/restart")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["message"], "Prometheus restarted.")
        process_start.assert_called_once()


class GrafanaControlTests(unittest.TestCase):
    def test_ui_shows_grafana_controls_and_local_url(self):
        client = TestClient(manager_app.app, client=("127.0.0.1", 12345))

        response = client.get("/")

        self.assertEqual(response.status_code, 200)
        self.assertIn("Start Grafana", response.text)
        self.assertIn("Stop Grafana", response.text)
        self.assertIn("http://127.0.0.1:3000", response.text)

    def test_grafana_status_reports_external_instance(self):
        client = TestClient(manager_app.app, client=("127.0.0.1", 12345))

        with (
            patch.object(manager_app, "_managed_grafana", None),
            patch.object(manager_app, "_port_is_open", new=AsyncMock(return_value=True)),
        ):
            response = client.get("/api/grafana/status")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "external")

    def test_start_starts_bundled_grafana_on_loopback(self):
        process = FakeProcess()
        client = TestClient(manager_app.app, client=("127.0.0.1", 12345))

        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory)
            executable = home / "bin" / "grafana.exe"
            executable.parent.mkdir()
            executable.touch()
            with (
                patch.object(manager_app, "GRAFANA_HOME", home),
                patch.object(manager_app, "GRAFANA_EXECUTABLE", executable),
                patch.object(manager_app, "GRAFANA_PROVISIONING_PATH", home / "provisioning"),
                patch.object(manager_app, "WORKSPACE_ROOT", home),
                patch.object(manager_app, "APPLICATIONS", {}),
                patch.object(manager_app, "_managed_grafana", None),
                patch.object(manager_app, "_port_is_open", new=AsyncMock(side_effect=[False, True])),
                patch("manager.subprocess.Popen", return_value=process) as start_process,
            ):
                response = client.post("/api/grafana/start")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "running")
        command = start_process.call_args.args[0]
        self.assertEqual(command[1], "server")
        self.assertEqual(command[2], f"--homepath={home}")
        environment = start_process.call_args.kwargs["env"]
        self.assertEqual(environment["GF_SERVER_HTTP_ADDR"], "127.0.0.1")
        self.assertEqual(environment["GF_SERVER_HTTP_PORT"], "3000")
        self.assertEqual(
            environment["GF_PATHS_PROVISIONING"],
            str(home / "provisioning"),
        )

    def test_provisions_prometheus_and_maps_dashboard_datasource(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            app_directory = root / "app"
            app_directory.mkdir()
            source_dashboard = {
                "__inputs": [
                    {"name": "DS_PROMETHEUS", "type": "datasource", "pluginId": "prometheus"}
                ],
                "__requires": [{"type": "datasource", "id": "prometheus"}],
                "uid": "demo",
                "title": "Demo",
                "panels": [
                    {"datasource": {"type": "prometheus", "uid": "${DS_PROMETHEUS}"}}
                ],
            }
            (app_directory / "visual.json").write_text(json.dumps(source_dashboard), encoding="utf-8")
            provisioning_path = root / "grafana-provisioning"

            with (
                patch.object(manager_app, "WORKSPACE_ROOT", root),
                patch.object(manager_app, "GRAFANA_PROVISIONING_PATH", provisioning_path),
                patch.object(
                    manager_app,
                    "APPLICATIONS",
                    {
                        "mini_wallet": ApplicationSpec(
                            app_id="mini_wallet",
                            name="Mini Wallet",
                            description="Wallet metrics",
                            port=8001,
                            app_directory="app",
                            entrypoint="app:app",
                            dashboard_filename="visual.json",
                        )
                    },
                ),
            ):
                manager_app._write_grafana_provisioning()

            datasource_config = (provisioning_path / "datasources" / "prometheus.yaml").read_text(
                encoding="utf-8"
            )
            dashboard_config = (provisioning_path / "dashboards" / "workspace.yaml").read_text(
                encoding="utf-8"
            )
            provisioned_dashboard = json.loads(
                (provisioning_path / "files" / "mini_wallet.json").read_text(encoding="utf-8")
            )

        self.assertIn("uid: workspace-prometheus", datasource_config)
        self.assertIn("url: http://127.0.0.1:9090", datasource_config)
        self.assertIn("updateIntervalSeconds: 10", dashboard_config)
        self.assertNotIn("__inputs", provisioned_dashboard)
        self.assertNotIn("__requires", provisioned_dashboard)
        self.assertEqual(
            provisioned_dashboard["panels"][0]["datasource"]["uid"],
            manager_app.GRAFANA_PROMETHEUS_UID,
        )

    def test_stop_stops_manager_owned_grafana(self):
        process = FakeProcess()
        client = TestClient(manager_app.app, client=("127.0.0.1", 12345))

        with patch.object(manager_app, "_managed_grafana", manager_app.ManagedGrafana(process=process)):
            response = client.post("/api/grafana/stop")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["status"], "stopped")
        self.assertEqual(process.returncode, 0)


if __name__ == "__main__":
    unittest.main()
