# challenge.md: individualized engineering exercise

**Exercise (as issued to me):** deploy the service itself: run it on real infrastructure
outside the development laptop, and diagnose and verify that deployment against my own work.

**Result:** the full stack runs unchanged on an Azure VM. The public API was verified from
outside. Three problems surfaced that never appeared on the laptop. Each was diagnosed with
measurements, fixed, and re-verified.

**Live service: [http://13.70.25.17:8000](http://13.70.25.17:8000)**

## 1. What was deployed

| Item | Value |
|---|---|
| Cloud / subscription | Azure for Students (no card; $100 credit, expires 2027-12-05) |
| Region | `eastasia` (Hong Kong). The subscription policy allows only uaenorth, austriaeast, centralindia, eastasia and koreacentral, and B-series sizes were restricted in centralindia and unavailable in uaenorth |
| VM | `vm-nvda`, Ubuntu 24.04, **Standard_B2ls_v2** (2 vCPU, 4 GB), 30 GB disk, static public IP `13.70.25.17` (about $1/day) |
| Network (NSG) | `22/tcp` only from my two egress addresses; `8000/tcp` from the Internet; everything else closed |
| Software | Docker 29.10 + Compose v5.8 via cloud-init; the repo at `main` (`de97dbb`, then the commit containing this file) |
| Secrets | `.env` copied over SSH with mode 600; the VM holds no GitHub credential (the code arrived as a `git bundle`, the data as the DVC cache) |
| Start command | `make data && docker compose up --build -d`, the same commands as on the laptop |

Why a VM and not a PaaS: the agent must poll every few seconds and keep receipts on disk.
Free PaaS tiers sleep or wipe storage (comparison in `../step11.md`, outside the repo).

## 2. Verification (all from outside the VM unless noted)

| Check | Command | Observed |
|---|---|---|
| Liveness | `curl http://13.70.25.17:8000/health` | `200 {"status":"ok","roll_no":"23I-0717"}` |
| Readiness | `curl http://13.70.25.17:8000/ready` | `200 {"ready":true,"model_version":"nvda-v1"}` |
| Agent started itself, no manual step | `/agent/status` | `OFFLINE_READY`, `last_action: PROMOTE`, mode `offline` |
| Popup page, API docs, metrics | `/`, `/docs`, `/metrics` | all `200` |
| Only 8000 is public | `curl http://13.70.25.17:{3001,9091,9093,5001}` | no connection (timeout) on all four |
| Monitoring stack (through SSH tunnel) | Grafana `/api/health`, Prometheus `/-/ready`, Alertmanager `/-/ready`, MLflow `/health` | all `200`; Prometheus targets `nvda-app` and `prometheus` both `up` |
| Model lineage on the VM | `/models/nvda-v1/meta.json` | outcome `promoted`, trained through 2018-02-07, MLflow run `793de059b519452d9b0ff9f2c6744449` |
| Slack delivery from the VM | test alert `NvdaAzureDeploymentTest` posted to Alertmanager | `alertmanager_notifications_total{integration="slack"} 1`, all failure counters `0`; webhook absent from `/api/v2/status` |
| Data integrity | `make data` on the VM | `data/nvda.csv: OK` (md5 `42b76342…`, DVC snapshot v2) |
| Tests | `make test` (laptop, same image) | 118 passed |

## 3. Problems found and how they were diagnosed

### 3.1 Half of all SSH connections timed out, and uploads crawled (network)
- **Symptom:** `ssh` alternated between working and `Connection timed out`. A 36 KB `scp` took
  46 s, and the 1 MB code bundle hung.
- **Hypotheses:** (a) a WSL MTU black hole, (b) the VM's sshd overloaded during cloud-init,
  (c) the NSG blocking some connections.
- **Test:** `ip link` showed MTU 1500 (normal). Then I asked for my public address three times:
  `curl api.ipify.org` → `149.40.228.114`, `203.99.61.238`, `149.40.228.114`. **My ISP sends
  traffic out through two NAT addresses**, and the SSH rule allowed only the first, so every
  connection leaving through the second was silently dropped.
- **Fix:** allow both /32 addresses in `ssh-from-owner` (still not the whole Internet).
- **Verified:** the same 1 MB bundle then uploaded in **6 s**, and no further timeouts.
- **Lesson:** "my IP" is not a constant. A single-IP firewall rule silently breaks some
  connections and looks exactly like packet loss.

### 3.2 MLflow used 2.4 GB of the VM's 3.8 GB (capacity)
- **Symptom:** after startup, `free -h` showed only 507 MiB available. `docker stats`:
  `nvda-mlflow-1 2.384GiB`, while the app used 161 MiB and Grafana 105 MiB.
- **Diagnosis:** `mlflow server --help` showed `-w, --workers ... (default: 4)`. Four
  processes, each loading the full MLflow server, for one client (the app). On the 11.6 GB
  laptop this was invisible (2.1 GB there too). On a 4 GB VM it leaves no headroom for a
  retrain, so an OOM kill was one drift event away.
- **Fix:** `--workers=1` in `compose.yaml`.
- **Verified:** MLflow **575 MiB**, VM available memory **2.4 GiB**. The UI and API still
  answer (MLflow `/health` 200 through the tunnel, startup run logged).
- I also checked whether the containers were being restarted: `docker inspect` showed
  `RestartCount=0` and `OOMKilled=false` for all five. "Up about a minute" was simply the
  real age. *A suspicion I ruled out with evidence rather than "fixing".*

### 3.3 First training run lost its MLflow lineage (startup race)
- **Symptom:** `meta.json` of the bootstrap model had `mlflow_run_id: null`. The app log said
  `MLflow logging failed (... Connection refused); continuing without a run id`.
- **Diagnosis:** this is the same race fixed on the laptop in Step 7 (DECISIONS §11): the app
  trains its bootstrap model before MLflow accepts connections. The retry budget (4 tries,
  5 s apart = 15 s) was enough on the laptop but not on the VM, where four MLflow workers
  most likely took longer to boot on 2 slower vCPUs (the fix below confirms it: with one worker the run was logged). The fail-safe behaved as designed: the model was
  still promoted and served, and only the lineage was missing.
- **Fix chosen:** none to the retry logic. A longer retry loop would also delay a synchronous
  late-start bootstrap during replay when MLflow is genuinely down (guarded by
  `test_unreachable_mlflow_does_not_block_training`, < 30 s). The real cause was the slow MLflow
  start, so fix 3.2 removes it: one worker boots faster.
- **Verified:** after `docker compose down -v && up -d` on the VM, the startup run was logged
  (`793de059…`, experiment `nvda-direction` created at 08:48:54Z). Agent `OFFLINE_READY`.

## 4. What I would still check before the live replay
- **Can the VM reach the instructor API?** The replay URL is not issued yet. If it is
  campus-only, the laptop must run the replay (same commands, `DATA_MODE=replay` in `.env`).
- **Clock:** deadlines are UTC. The VM uses Azure's time sync (`timedatectl`: NTP service active, clock synchronized).
- **Cost control:** `az vm deallocate -g rg-nvda -n vm-nvda` after the replay stops compute
  charges; the disk and volumes are kept.
- **Residual risks:** a single VM with no redundancy. Port 8000 is public without
  authentication (the read-only API plus the rate-capped, SSRF-guarded subscription endpoint;
  DECISIONS §12). Plain HTTP (no TLS certificate on a bare IP).

## 5. Reproduce
```bash
az group create -n rg-nvda -l eastasia
az vm create -g rg-nvda -n vm-nvda --image Canonical:ubuntu-24_04-lts:server:latest \
  --size Standard_B2ls_v2 --admin-username azureuser --ssh-key-values ~/.ssh/nvda_azure.pub \
  --os-disk-size-gb 30 --public-ip-sku Standard --nsg-rule NONE --custom-data cloud-init.yaml  # installs Docker
az network nsg rule create -g rg-nvda --nsg-name vm-nvdaNSG -n ssh-from-owner --priority 100 \
  --protocol Tcp --destination-port-ranges 22 --source-address-prefixes <ip1>/32 <ip2>/32
az network nsg rule create -g rg-nvda --nsg-name vm-nvdaNSG -n app-8000-public --priority 110 \
  --protocol Tcp --destination-port-ranges 8000 --source-address-prefixes Internet
# ship code (git bundle), .dvc/cache and .env over scp, then on the VM:
make data && docker compose up --build -d
```
