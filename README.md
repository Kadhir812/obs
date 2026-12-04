# Application Metrics Workspace

This workspace contains a local manager for Python ASGI applications, Prometheus, and Grafana. It also documents the intended two-VM deployment. The local workflow is implemented; the cross-VM workflow is a target design and still needs development.

## Current local setup

The manager, applications, Prometheus, and Grafana run on the same machine:

- Manager UI: `http://127.0.0.1:8000`
- Prometheus: `http://127.0.0.1:9090`
- Grafana: `http://127.0.0.1:3000`
- Prometheus data: `prom-data\`
- App registry: `applications.json`
- Scrape configuration: `prometheus.yml`

The manager binds to `127.0.0.1`. Prometheus targets also use `127.0.0.1`, so this setup is not currently reachable across VMs.

### Start the workspace

From PowerShell in `C:\obs`:

```powershell
py -m venv venv
.\venv\Scripts\python.exe -m pip install -r requirements.txt
.\venv\Scripts\python.exe -m uvicorn manager:app --host 127.0.0.1 --port 8000
```

Open `http://127.0.0.1:8000`. Use **Restart Prometheus** to start or restart Prometheus, and **Start Grafana** to start Grafana. The manager controls these as local processes.

### Register and monitor an app

1. Put the Python ASGI app inside its own workspace directory.
2. In the manager UI, register its ID, directory, ASGI entrypoint (for example `main:app`), and port.
3. Use **Add scrape config** to attach a job and metrics path, usually `/metrics`.
4. Restart Prometheus to load the updated local `prometheus.yml`.
5. Upload the app's `visual.json` or `dashboard.json` from its card.
6. Start the app. Prometheus scrapes its configured target while Prometheus is running.

The manager creates an application card when the app is registered. Adding a scrape config and uploading a dashboard are separate steps. Each app currently has one dashboard file.

When a dashboard is uploaded, the manager saves it in the app directory and creates a Grafana provisioning copy under `grafana-provisioning\files\`. Grafana reads that local directory and loads dashboards into its **Workspace** folder. The manager also provisions the Prometheus datasource.

### Current lifecycle and history behavior

- **Start** and **Stop** control the app process only. Starting an app does not start Prometheus.
- Stopping an app does not remove its scrape job. Prometheus continues attempting the configured target and reports it as down.
- Samples already collected remain in `prom-data\` while that data is preserved, subject to Prometheus retention. Configure persistent storage and an appropriate retention period for longer-term records.
- `prometheus.yml` uses a 5-second scrape interval. A very short app run may finish before Prometheus collects a sample.

Run the manager tests with:

```powershell
.\venv\Scripts\python.exe -m unittest test_app.py
```

## Intended two-VM deployment

The target architecture is:

| VM | Responsibilities |
| --- | --- |
| Application VM | Central manager UI, project applications, and each project's source dashboard JSON (such as `visual.json`). |
| Infrastructure VM | Always-on Prometheus and Grafana, Prometheus scrape configuration and data, and Grafana provisioning/dashboard data. |

Use private network addresses; the following are examples only:

- Application VM: `10.0.1.20`
- Infrastructure VM: `10.0.2.10`
- App metrics endpoint: `http://10.0.1.20:8001/metrics`

Prometheus on the infrastructure VM needs a target like:

```yaml
scrape_configs:
  - job_name: mini_wallet
    metrics_path: /metrics
    static_configs:
      - targets: ["10.0.1.20:8001"]
```

The application must listen on a network-reachable interface, not only `127.0.0.1`. The application VM firewall should allow the infrastructure VM to reach the metrics port.

### Required cross-VM flow

The current code writes scrape configuration and Grafana provisioning files locally. It does not send them to another VM. To implement the target design:

1. The UI sends app registration or Start/Stop requests to the manager on the application VM.
2. The manager sends an authenticated HTTPS request over the private network to a management API on the infrastructure VM.
3. For scraping, that API updates Prometheus service discovery/configuration on the infrastructure VM. Starting an app adds its target; stopping it removes the active target. Removing a target does not erase samples already stored in Prometheus.
4. For dashboards, the manager sends the dashboard JSON to an infrastructure-side dashboard API. That service validates it and either writes it into Grafana's local provisioning directory or updates the dashboard through Grafana's API.
5. Grafana queries Prometheus on the infrastructure VM and displays the app's dashboard.

An example dashboard API URL might be `https://10.0.2.10:8443/api/dashboards`; this endpoint does **not** exist in the current workspace and must be implemented. The scrape-configuration API also needs to be implemented on the infrastructure VM.

Secure the management APIs with TLS and authentication, and restrict firewall access to the application VM. Do not expose unauthenticated configuration or reload endpoints, Prometheus, or Grafana publicly. Keep Prometheus TSDB and Grafana dashboard storage on persistent infrastructure-VM storage.

## Cost and availability notes

Prometheus and Grafana can stay on a small, always-on infrastructure VM while apps are stopped on the application VM. VM billing is based on the VM's running state, not just whether an app process is active. Keeping monitoring available while stopping application compute therefore requires separate VMs (or equivalent separately managed services).
