# Two-VM UI Flow

Example private IPs (replace with the actual VM IPs):

- Application VM: `10.0.1.20`
- Infrastructure VM: `10.0.2.10`

## One-time setup

On the **Infrastructure VM**:

1. Install Prometheus and Grafana.
2. Configure Prometheus to watch `D:\Monitoring\targets\*.json`.
3. Configure Grafana's provisioning path as `D:\Monitoring\grafana-provisioning\files`.
4. Set up the authenticated Infrastructure VM API and allow network traffic between the VMs.

On the **Application VM**:

1. Install the manager and put application source code in its workspace.
2. Configure the manager with the Infrastructure VM API URL, for example `https://10.0.2.10:8443`, and its authentication token.
3. Make the manager UI reachable by the user. Allow the Infrastructure VM to connect to app metrics ports.

## Add an application from the UI

1. From a browser, open the manager UI: `https://10.0.1.20:8000`.
2. Click **Add application**. Enter the app ID, name, app directory, ASGI entrypoint (for example `app:app`), and port (for example `8001`). The app's source code must already be on the Application VM.
3. Click **Save/Add**. The manager saves the registration and displays a card for that app.
4. On the new card, click **Add scrape config**. Enter a Prometheus job name (for example `mini_wallet`) and metrics path (usually `/metrics`). The target is the Application VM's private IP plus the app port: `10.0.1.20:8001`.
5. On the card, click **Update JSON** and select that app's `visual.json`.

## What the UI sends to the Infrastructure VM

The manager sends authenticated HTTPS requests to the Infrastructure VM API:

- Scrape target: `PUT https://10.0.2.10:8443/api/targets/mini_wallet`
- Dashboard JSON: `PUT https://10.0.2.10:8443/api/dashboards/mini_wallet`

For the scrape target, the Infrastructure VM API writes:

**File:** `D:\Monitoring\targets\mini_wallet.json`

```json
[
  {
    "targets": ["10.0.1.20:8001"],
    "labels": {
      "app": "mini_wallet"
    }
  }
]
```

Prometheus is configured on the Infrastructure VM to read those files:

```yaml
scrape_configs:
  - job_name: apps
    file_sd_configs:
      - files: ["D:/Monitoring/targets/*.json"]
```

Prometheus discovers `mini_wallet.json` and scrapes `http://10.0.1.20:8001/metrics`.

For the dashboard, the Infrastructure VM API saves the uploaded JSON:

**File:** `D:\Monitoring\grafana-provisioning\files\mini_wallet.json`

Grafana reads dashboards from `D:\Monitoring\grafana-provisioning\files` and displays this dashboard in its configured folder, for example **Projects**. The API creates these directories if they do not exist. The Grafana service account needs read access to the dashboard folder.

## Start and stop an application

1. Click **Start** on the app card. The manager starts the app on the Application VM.
2. The manager calls `PUT /api/targets/mini_wallet` on the Infrastructure VM API. Prometheus discovers the target file and starts scraping the app.
3. Open Grafana at `https://10.0.2.10:3000`, then open the app dashboard in **Projects**.
4. Click **Stop** on the app card. The manager stops the app and calls `DELETE /api/targets/mini_wallet`.
5. The Infrastructure VM API deletes `D:\Monitoring\targets\mini_wallet.json`. Prometheus stops collecting new samples for the app. Existing samples remain in Prometheus storage until its retention period expires.

Prometheus and Grafana run on the Infrastructure VM and can remain running while apps are stopped. If the UI has buttons to start or stop them, those buttons must call authenticated service-control endpoints on the Infrastructure VM.

## Current implementation status

The workspace currently runs the manager, Prometheus, and Grafana locally. The Infrastructure VM API and the manager's cross-VM requests described in this document are not implemented yet. The IP addresses, API host, API paths, and `D:\Monitoring\...` folders above are examples to configure for deployment.
