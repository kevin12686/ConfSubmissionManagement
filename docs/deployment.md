# Deployment

Run from the repo root. Change the example values, preview, then apply.
For backup/recovery and tuning see [Operations](operations.md).
For non-Docker startup see [Native setup](developer_guide.md#native-setup).

## Prerequisites

| Host | Required |
| --- | --- |
| CFM / CPU | Git, Python 3, Docker Engine/Desktop with Compose v2 |
| GPU | Linux Docker with native CDI enabled (on by default in Engine 28.3+), Compose with CDI device support, NVIDIA driver and Container Toolkit with a valid CDI device |
| First setup | Internet for images/models; user can run Docker |
| Access | Trusted network or protected gateway; CFM has no editor login |

On each host, clone once (use the existing checkout for updates):

```bash
git clone https://github.com/kevin12686/ConfSubmissionManagement.git
cd ConfSubmissionManagement
docker version
docker compose version
```

## 1. CFM + Shared CPU Worker

On the **CFM host**:

```bash
PROJECT=sms-conf-dsa
PORT=8000

python3 scripts/deploy.py conference --name "$PROJECT" --port "$PORT" --dry-run
python3 scripts/deploy.py conference --name "$PROJECT" --port "$PORT"
```

Open `http://127.0.0.1:8000/` (use your chosen port).
Models, tokens and the shared CPU worker are automatic. Repeat with a different
project/port for another conference.

| Value / generated file | Meaning |
| --- | --- |
| `PROJECT` | Unique, stable Compose identity |
| `PORT` | Unused host port |
| `.env.sms-conf-dsa` | Conference configuration and secrets |
| `runtime/comparison-slave/worker.env` | Shared CPU worker settings |
| `runtime/comparison-slave/clients.json` | Separate token per conference |
| `runtime/rapidocr-models/` | Checksum-verified models |

**Already deployed?** Use [Update](#3-update), not a new project name or copied
example env. Existing `.env.dsa` is discovered by its `COMPOSE_PROJECT_NAME`.
For LAN/tunnel browser access, set the existing env's `SMS_BIND_HOST` and
`SMS_ALLOWED_HOSTS` as described in [Conference Settings](operations.md#conference-settings).

## 2. Optional Remote GPU Worker

On the **GPU host**:

```bash
nvidia-ctk cdi list

PROJECT=sms-conf-dsa
BIND=127.0.0.1
ENDPOINT=https://gpu.example.com

python3 scripts/deploy.py worker --init --gpu \
  --bind-host "$BIND" --endpoint "$ENDPOINT" --client "$PROJECT" --dry-run
python3 scripts/deploy.py worker --init --gpu \
  --bind-host "$BIND" --endpoint "$ENDPOINT" --client "$PROJECT"
```

| Parameter | Meaning |
| --- | --- |
| `--client` | Exact conference `COMPOSE_PROJECT_NAME`; repeat for several |
| `--bind-host` | `127.0.0.1` for host tunnel; LAN IP for LAN; `0.0.0.0` for all IPv4 interfaces |
| `--endpoint` | CFM-reachable origin, HTTPS hostname or `http://LAN-IP:8091`; never `0.0.0.0` |
| `--init` | First setup only; refuses existing identity/data |
| `--gpu` | Select CUDA; stored for later updates |

The GPU overlay uses one native CDI device. The default is `nvidia.com/gpu=0`;
keep your existing `CFM_SLAVE_GPU_DEVICE` index or GPU UUID. With NVIDIA Container
Toolkit 1.18+ the CDI spec is normally generated automatically. If the expected
device is not listed, fix CDI before deployment; the updater will not fall back
to the legacy GPU hook. See [NVIDIA CDI setup](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/cdi-support.html).

### Connect Each Conference

The GPU host creates
`runtime/comparison-slave/enrollments/sms-conf-dsa.json`.
On the **CFM host**, replace the SSH host/path, then copy it privately:

```bash
scp kevin@gpu-host:/absolute/path/ConfSubmissionManagement/runtime/comparison-slave/enrollments/sms-conf-dsa.json /tmp/sms-conf-dsa.json
chmod 600 /tmp/sms-conf-dsa.json
```

For Cloudflare Access, configure the [headers below](#cloudflare-access-or-custom-headers)
**before** connecting. Then run on the CFM host:

```bash
python3 scripts/deploy.py conference --name sms-conf-dsa \
  --remote-enrollment /tmp/sms-conf-dsa.json --dry-run
python3 scripts/deploy.py conference --name sms-conf-dsa \
  --remote-enrollment /tmp/sms-conf-dsa.json
```

Enrollment fills remote URL/token. Existing values must agree; no credentials
are silently overwritten. Keep enrollment files private, out of Git.

To add another conference later, on the GPU host:

```bash
python3 scripts/deploy.py worker --client sms-conf-qrs --endpoint https://gpu.example.com
```

Transfer/import its own JSON; do not reuse another conference's token.

### Cloudflare Access Or Custom Headers

In **each conference's existing CFM env**, add real service-token values:

```dotenv
CFM_COMPARISON_REMOTE_HEADERS='{"CF-Access-Client-Id":"REPLACE_ME","CF-Access-Client-Secret":"REPLACE_ME"}'
```

| Gateway item | Setup |
| --- | --- |
| Tunnel | Worker hostname -> published worker port |
| Host `cloudflared` | Can target `http://127.0.0.1:8091` |
| Container `cloudflared` | Use reachable Docker/LAN address, not its own localhost |
| Access Application | Service Auth policy allowing that service token |
| Headers | One-line JSON; used on every remote request/preflight |

Worker bearer token is separate from Cloudflare credentials.
Direct env configuration is also supported: remote URL is the reachable origin;
remote token is that conference enrollment's `token`.
Keep envs mode 0600. Never publish secrets or override `Authorization`/`Host`.
After env changes, update that conference; restart alone does not reload Compose env.

### One-Time Draft Comparison

A configured remote GPU is tried first, using the same worker URL, token and
custom headers. Update CFM and the GPU worker together; no new env settings are
needed. With no configured remote, or after explicit confirmation when GPU
cannot start, Local CPU uses the CFM host's approved models and OCR dependencies.

The bundled WSGI/Nginx stack streams the one-time request and honors
`X-Accel-Buffering: no` on its response. On any additional gateway, allow
`GET` and `POST /v1/compare-once` on the worker and stream without disk spooling,
body logging or caching. The worker POST limit must allow two 64 MiB PDFs plus
16 bytes of framing. Both HTTP hops must allow the OCR runtime; a gateway with a
shorter timeout can end the request before the comparison completes. There is
no result to recover after disconnect. CFM never automatically resends PDFs or
switches to Local CPU.

## 3. Update

Pause new comparisons. **Update GPU first, then CFM/local CPU from the same
code revision.** Preserve all existing envs, names, tokens and volumes.

On the **GPU host**:

```bash
git pull --ff-only
python3 scripts/update_docker_instances.py --dry-run
python3 scripts/update_docker_instances.py
```

This selects an existing standalone CUDA worker if the checkout has the default
`worker.env` and no conference plans. For a custom env, a removed worker container,
or a checkout that also manages conferences, use `python3 scripts/deploy.py worker`
with `--env-file <path>` when needed. The first CDI update preflights CUDA and the
approved models, then recreates only that worker; it reuses the existing volume,
endpoint and token. A plain restart does not apply the new device configuration.
The CDI change does not require CFM re-enrollment or a compute protocol update.
Comparisons saved under an earlier GPU runtime may need to be rebuilt. This
does not change the paper files, reviews or publication selection.

**After a host driver update**, finish the planned reboot and check `nvidia-smi`
on the GPU host. Verify the NVIDIA CDI refresh succeeded; if not, repair it
before rerunning the updater. See [GPU host upgrade recovery](troubleshooting.md#gpu-host-upgrade-recovery).

On GPU updates, the updater checks the local Linux host driver when it can
identify the Docker daemon as local. It also checks the selected CDI device and
loads CUDA OCR models in an isolated container **before building**. It uses the
existing worker's image ID when Docker can still resolve it. If Docker confirms
that ID is missing (or there is no worker container), the updater uses the
configured local GPU image tag, normally `cfm-comparison-slave:gpu`, resolved to
an immutable ID. It does not pull an image for the probe or deploy the fallback
image. Docker inspection errors other than a confirmed missing image stop the
update.

If neither image is available, an update stops before building and tells you to
restore a local GPU image. An explicit first-time initialization with no local
image instead defers the container probe to the first candidate. The probe has
no network, credentials or worker data volume. The newly built image must pass
its own preflight before cutover. The updater does not reboot the host, refresh
system services or modify drivers.

On the **CFM host**:

```bash
git pull --ff-only
python3 scripts/update_docker_instances.py --dry-run
python3 scripts/update_docker_instances.py
```

| Option / behavior | Meaning |
| --- | --- |
| `--project sms-conf-dsa` on updater | One conference; repeat for several, omit for all |
| `--env-file <path>` on worker | Non-default **existing** worker env |
| Default worker env | Only `runtime/comparison-slave/worker.env`; no search/invention |
| Backend | Stored CPU/CUDA; ordinary update needs no `--gpu` |
| `--offline` | Selected models must already exist |
| `--create-missing` on updater | Explicitly create new env-declared conferences; normally skipped |
| `--dry-run` | Planning only, not build/live API/runtime validation |

Missing worker env/auth means **restore original files**, not `--init`.
Run the GPU update on the GPU host; the CFM host does not update a remote worker.
Never use `docker compose down -v` to update.

## 4. Verify

- Formatting > Comparison services: intended release, CPU/GPU and Ready.
- Details: intended models, pages/threads, timeout and GPU idle state.
- Dashboard: intended conference/data; open a PDF and check Error Report.

See [Operations](operations.md) for token-safe CLI status, backup and recovery.
