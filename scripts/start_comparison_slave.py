#!/usr/bin/env python3
"""Build, preflight, then start/update only the standalone comparison worker."""

import csv
import io
import json
import os
from pathlib import Path
import re
import shlex
import stat
import subprocess
import sys
import tempfile
import uuid

ROOT = Path(__file__).resolve().parent.parent
SERVICE = "comparison-slave"
MAX_CONFIG_BYTES = 2 * 1024 * 1024
MAX_DIAGNOSTIC_BYTES = 64 * 1024
IMAGE_ID = re.compile(r"sha256:[0-9a-f]{64}")
GPU_RUNTIME_PROBE = """
import subprocess

try:
    subprocess.run(["nvidia-smi", "-L"], check=True, timeout=10)
except (OSError, subprocess.SubprocessError):
    raise SystemExit("CFM_GPU_CHECK:nvml")

from submissions.services.rapidocr_comparison.runtime import build_recognizer, validate_models

try:
    validate_models()
except (OSError, ValueError):
    raise SystemExit("CFM_GPU_CHECK:models")

try:
    build_recognizer()
except Exception:
    raise SystemExit("CFM_GPU_CHECK:cuda")
"""


class DeploymentError(RuntimeError):
    pass


class LocalImageNotFound(DeploymentError):
    """Docker explicitly reported that the requested image does not exist."""


class WorkerCutoverStartedError(DeploymentError):
    """A replacement was attempted; retain its credentials/config for recovery."""


def compose_environment():
    # The explicitly selected worker env file, not a conference shell, owns settings.
    return {key: value for key, value in os.environ.items()
            if not key.startswith(("COMPOSE_", "CFM_SLAVE_"))
            and not key.startswith("CFM_RAPIDOCR_")
            and key not in {"CFM_COMPARISON_NETWORK", "CFM_GPU_MODEL_IDLE_SECONDS"}}


def run(command, *, environment, timeout, capture=False, diagnose=None):
    try:
        with tempfile.TemporaryFile() as output, tempfile.TemporaryFile() as errors:
            result = subprocess.run(command, cwd=ROOT, env=environment, timeout=timeout,
                                    stdout=output if capture else None, stderr=errors, check=False)
            if result.returncode:
                # Compose diagnostics can echo interpolated configuration values.
                if diagnose:
                    for stream in (output, errors):
                        stream.seek(0)
                    detail = b"\n".join(stream.read(MAX_DIAGNOSTIC_BYTES) for stream in (output, errors))
                    raise diagnose(detail.decode("utf-8", errors="replace"))
                raise DeploymentError(f"Docker command failed with exit status {result.returncode}; inspect Docker diagnostics without exposing secrets.")
            if not capture:
                return ""
            output.seek(0)
            data = output.read(MAX_CONFIG_BYTES + 1)
            if len(data) > MAX_CONFIG_BYTES:
                raise DeploymentError("Docker configuration response exceeds the safe limit.")
            return data.decode("utf-8")
    except (OSError, UnicodeError, subprocess.TimeoutExpired) as exc:
        raise DeploymentError(f"Docker command could not complete ({type(exc).__name__}).") from exc


def gpu_device(service):
    devices = service.get("devices", [])
    device = devices[0] if isinstance(devices, list) and len(devices) == 1 else None
    if isinstance(device, dict):
        # Compose also serializes devices as normalized source/target mappings.
        source = device.get("source")
        device = source if device.get("target") == source and device.get("permissions", "rwm") == "rwm" else None
    reservations = (service.get("deploy") or {}).get("resources", {}).get("reservations", {})
    if (not isinstance(device, str) or not re.fullmatch(r"nvidia\.com/gpu=(?:[0-9]+|GPU-[a-fA-F0-9-]+)", device)
            or service.get("gpus") or reservations.get("devices")):
        raise DeploymentError("GPU worker requires one native NVIDIA CDI device. Set CFM_SLAVE_GPU_DEVICE to its index or GPU UUID from nvidia-ctk cdi list; do not mix CDI and GPU reservations.")
    return device


def validate_config(config, *, gpu):
    if not isinstance(config, dict) or set(config.get("services", {})) != {SERVICE}:
        raise DeploymentError("The worker Compose project must contain only comparison-slave.")
    project = config.get("name", "")
    if not isinstance(project, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,127}", project):
        raise DeploymentError("Set a valid, separate CFM_SLAVE_PROJECT_NAME.")
    service = config["services"][SERVICE]
    backend = service.get("environment", {}).get("CFM_OCR_BACKEND")
    if backend != ("cuda" if gpu else "cpu"):
        raise DeploymentError("Worker backend does not match the explicit CPU/GPU selection.")
    if gpu:
        gpu_device(service)
    if not service.get("healthcheck", {}).get("test") or service["healthcheck"].get("disable"):
        raise DeploymentError("Worker deployment requires its readiness healthcheck.")
    source = config.get("secrets", {}).get("clients", {}).get("file", "")
    clients = Path(source)
    if not source or not clients.is_absolute() or clients.is_symlink() or not clients.is_file():
        raise DeploymentError("Provision the clients JSON as a regular non-symlink file before deployment.")
    info = clients.stat()
    if info.st_size > 65536 or (os.name != "nt" and stat.S_IMODE(info.st_mode) & 0o077):
        raise DeploymentError("The clients JSON must be at most 64 KiB with private mode 0600.")
    models = [mount for mount in service.get("volumes", []) if mount.get("target") == "/opt/rapidocr-models"]
    if len(models) != 1 or models[0].get("type") != "bind" or not models[0].get("read_only"):
        raise DeploymentError("Worker models require the read-only model-directory bind mount.")
    directory = Path(models[0].get("source", ""))
    if not directory.is_absolute() or directory.is_symlink() or not directory.is_dir():
        raise DeploymentError("Provision the approved model directory before deployment; models are never downloaded automatically.")
    return project


def configuration(env_file, *, gpu=False):
    env_file = Path(env_file).expanduser().resolve(strict=True)
    if not env_file.is_file():
        raise DeploymentError("--env-file must name a worker environment file.")
    environment = compose_environment()
    base = ["docker", "compose", "--project-directory", str(ROOT), "--env-file", str(env_file),
            "-f", str(ROOT / "compose.comparison-slave.yml")]
    if gpu:
        base += ["-f", str(ROOT / "compose.comparison-slave.gpu.yml")]
    try:
        config = json.loads(run(base + ["config", "--format", "json"], environment=environment, timeout=30, capture=True))
    except (ValueError, TypeError) as exc:
        raise DeploymentError("Compose returned invalid worker configuration.") from exc
    return config, base, environment


def model_options(config):
    env = config.get("services", {}).get(SERVICE, {}).get("environment", {})
    options = {"det_model": env.get("CFM_RAPIDOCR_DET_MODEL", "small"),
               "rec_model": env.get("CFM_RAPIDOCR_REC_MODEL", "small")}
    if any(value not in {"small", "medium"} for value in options.values()):
        raise DeploymentError("Worker detection/recognition models must be small or medium.")
    bounds = [("CFM_RAPIDOCR_PAGES", 4 if env.get("CFM_OCR_BACKEND") == "cuda" else 2, 1, 8),
              ("CFM_RAPIDOCR_TIMEOUT", 300, 30, 3600)]
    if env.get("CFM_OCR_BACKEND") == "cuda":
        bounds.append(("CFM_GPU_MODEL_IDLE_SECONDS", 1800, 0, 86400))
    for name, default, low, high in bounds:
        try:
            value = int(env.get(name, default))
        except (TypeError, ValueError) as exc:
            raise DeploymentError(f"{name} must be an integer from {low} to {high}.") from exc
        if not low <= value <= high:
            raise DeploymentError(f"{name} must be between {low} and {high}.")
    return options


def gpu_diagnostic(detail, *, otherwise):
    """Translate bounded diagnostics to fixed messages; never echo Docker output."""
    text = detail.lower()
    if "driver/library version mismatch" in text or "nvrm: api mismatch" in text:
        return DeploymentError("NVIDIA driver/library version mismatch on the Docker host. Finish the pending driver upgrade "
                               "with a planned reboot; verify nvidia-smi, then retry.")
    if ("nvidia" in text and "no such file or directory" in text
            and ("mount request" in text or "error mounting" in text)):
        return DeploymentError("NVIDIA CDI references a missing host mount (driver library or persistence socket). "
                               "Verify host nvidia-smi, then regenerate CDI via nvidia-cdi-refresh.service and retry.")
    if "unresolvable cdi" in text or "failed to inject cdi" in text or "cdi is not enabled" in text:
        return DeploymentError("Docker could not resolve the selected NVIDIA CDI device. Check native CDI support, "
                               "nvidia-ctk cdi list, and CFM_SLAVE_GPU_DEVICE.")
    if "cfm_gpu_check:models" in text:
        return DeploymentError("The GPU probe could not read or verify the selected OCR models. Check the read-only model mount and pinned checksums.")
    if "cfm_gpu_check:cuda" in text:
        return DeploymentError("The GPU device was visible, but CUDA OCR sessions could not initialize. Check the CUDA/provider dependencies and worker resource settings.")
    if "cfm_gpu_check:nvml" in text or "failed to initialize nvml" in text:
        return DeploymentError("The NVIDIA GPU is not usable in the CDI container. Check host nvidia-smi and the selected device's CDI configuration.")
    return DeploymentError(otherwise)


def verify_host_driver(environment):
    # Never run a local NVML check against an SSH/TCP Docker daemon or a VM.
    if not sys.platform.startswith("linux"):
        return
    endpoint = environment.get("DOCKER_HOST") if not environment.get("DOCKER_CONTEXT") else None
    if not endpoint:
        endpoint = run(["docker", "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"],
                       environment=environment, timeout=10, capture=True).strip()
    if not endpoint.startswith("unix://"):
        return
    # A Unix socket alone does not prove we are on the server (e.g. Desktop).
    host = run(["docker", "info", "--format", "{{.Name}}"], environment=environment, timeout=10, capture=True)
    if host.strip() != os.uname().nodename:
        return
    try:
        run(["nvidia-smi", "-L"], environment=environment, timeout=10, capture=True,
            diagnose=lambda detail: gpu_diagnostic(detail, otherwise="Host NVIDIA GPU check failed. Run nvidia-smi on the Docker host before deploying."))
    except DeploymentError as exc:
        if isinstance(exc.__cause__, FileNotFoundError):
            raise DeploymentError("nvidia-smi is missing on the Docker host. Install the matching NVIDIA driver utilities before deploying.") from None
        raise


def probe_container(command, name, *, environment, diagnose=None, capture=False):
    try:
        return run(command, environment=environment, timeout=120, diagnose=diagnose, capture=capture)
    except (DeploymentError, KeyboardInterrupt):
        # A cancelled CLI does not necessarily remove its named one-off container.
        try:
            run(["docker", "rm", "--force", name], environment=environment, timeout=15, capture=True)
        except DeploymentError:
            pass
        raise


def inspect_local_image(reference, *, environment):
    def diagnose(detail):
        error = detail.strip().removeprefix("Error response from daemon: ")
        if error == f"No such image: {reference}":
            return LocalImageNotFound("The requested GPU worker image is missing from the local Docker image store.")
        return DeploymentError("Docker could not inspect the local GPU worker image. Check Docker connectivity and access; no alternate image was selected.")

    image = run(["docker", "image", "inspect", "--format", "{{.Id}}", reference],
                environment=environment, timeout=30, capture=True, diagnose=diagnose).strip()
    if not IMAGE_ID.fullmatch(image) or (IMAGE_ID.fullmatch(reference) and image != reference):
        raise DeploymentError("Docker did not return the expected immutable GPU worker image ID.")
    return image


def gpu_probe_image(service, project, *, environment, initialize):
    ids = run(["docker", "ps", "-aq", "--no-trunc", "--filter", f"label=com.docker.compose.project={project}",
               "--filter", f"label=com.docker.compose.service={SERVICE}"],
              environment=environment, timeout=30, capture=True).split()
    if len(ids) > 1 or any(not re.fullmatch(r"[0-9a-f]{64}", value) for value in ids):
        raise DeploymentError("Cannot identify a unique existing GPU worker for the pre-build probe.")
    if ids:
        recorded = run(["docker", "container", "inspect", "--format", "{{.Image}}", ids[0]],
                       environment=environment, timeout=30, capture=True).strip()
        if not IMAGE_ID.fullmatch(recorded):
            raise DeploymentError("The existing GPU worker did not report a valid immutable image ID.")
        try:
            return inspect_local_image(recorded, environment=environment)
        except LocalImageNotFound:
            pass
    try:
        image = inspect_local_image(service["image"], environment=environment)
    except LocalImageNotFound as exc:
        if ids:
            raise DeploymentError("No local GPU probe image is available: the existing worker's image ID and the configured GPU image tag are both missing. Restore one locally before updating.") from exc
        if not initialize:
            raise DeploymentError("No local GPU probe image is available: no worker container or configured GPU image tag was found. Restore the local GPU image before updating.") from exc
        print("No local GPU worker image exists yet. The CUDA/container probe will validate the first candidate after build.")
        return None
    if ids:
        print("The existing worker's image is missing locally. Checking the local GPU-tagged image before build.")
    return image


def verify_gpu_before_build(service, project, *, environment, initialize=False):
    verify_host_driver(environment)
    image = gpu_probe_image(service, project, environment=environment, initialize=initialize)
    if image is None:
        return
    model_mount = next(m for m in service["volumes"] if m["target"] == "/opt/rapidocr-models")
    fields = io.StringIO()
    csv.writer(fields, lineterminator="").writerow((
        "type=bind", f"source={model_mount['source']}", "target=/opt/rapidocr-models", "readonly",
    ))
    name = "cfm-gpu-host-probe-" + uuid.uuid4().hex
    command = ["docker", "run", "--rm", "--pull", "never", "--name", name, "--network", "none",
               "--read-only", "--tmpfs", "/tmp:rw,nosuid,nodev", "--device", gpu_device(service),
               "--mount", fields.getvalue(), "--entrypoint", "python"]
    for option, key in (("--memory", "mem_limit"), ("--memory-swap", "memswap_limit"), ("--pids-limit", "pids_limit")):
        if key in service:
            command.extend((option, str(service[key])))
    for key, value in service["environment"].items():
        if key.startswith("CFM_RAPIDOCR_") or key == "CFM_OCR_BACKEND":
            command.extend(("--env", f"{key}={value}"))
    command += [image, "-B", "-c", GPU_RUNTIME_PROBE]
    probe_container(command, name, environment=environment, capture=True,
                    diagnose=lambda detail: gpu_diagnostic(detail, otherwise="The isolated NVIDIA CDI/CUDA probe could not start or complete. Check Docker native CDI and the worker's model/runtime prerequisites."))


def deploy(env_file, *, gpu=False, dry_run=False, wait_seconds=240, initialize=False):
    config, base, environment = configuration(env_file, gpu=gpu)
    model_options(config)
    project = validate_config(config, gpu=gpu)
    base += ["--project-name", project]
    existing = run(["docker", "ps", "-a", "--filter", f"label=com.docker.compose.project={project}",
                    "--format", '{{.Label "com.docker.compose.service"}}'],
                   environment=environment, timeout=30, capture=True)
    if any(name.strip() != SERVICE for name in existing.splitlines()):
        raise DeploymentError("Selected project already owns non-worker containers; choose a separate worker project.")
    probe = "cfm-worker-preflight-" + uuid.uuid4().hex
    build = base + ["build", SERVICE]
    check = base + ["run", "--rm", "--no-deps", "-T", "--name", probe,
                    "--entrypoint", "python", "-e", f"CFM_SLAVE_ROOT=/tmp/{probe}",
                    SERVICE, "-m", "comparison_slave.entrypoint", "--preflight"]
    start = base + ["up", "-d", "--no-build", "--force-recreate", "--wait", "--wait-timeout", str(wait_seconds), SERVICE]
    print(f"Worker project: {project}; backend: {'cuda' if gpu else 'cpu'}")
    if dry_run:
        for command in (build, check, start):
            print(shlex.join(command))
        print("Dry run: no image build, runtime probe, container start or service change performed.")
        return
    if gpu:
        print("Checking Docker host NVIDIA driver, native CDI and CUDA models before build...")
        try:
            verify_gpu_before_build(config["services"][SERVICE], project, environment=environment, initialize=initialize)
        except DeploymentError:
            print("GPU pre-build check failed; no candidate was built or worker recreated.", file=sys.stderr)
            raise
    print("Building candidate worker image...")
    run(build, environment=environment, timeout=1800)
    print("Validating private clients and actual model/provider sessions in disposable storage...")
    diagnose = None
    if gpu:
        diagnose = lambda detail: gpu_diagnostic(detail, otherwise="The candidate GPU worker failed runtime validation. Check CUDA/provider dependencies, approved models and private client configuration.")
    try:
        probe_container(check, probe, environment=environment, diagnose=diagnose, capture=gpu)
    except DeploymentError:
        print("Worker preflight failed; the existing worker was not stopped or recreated.", file=sys.stderr)
        raise
    print("Preflight passed; starting worker and waiting for readiness...")
    try:
        run(start, environment=environment, timeout=wait_seconds + 60)
    except (DeploymentError, KeyboardInterrupt) as exc:
        raise WorkerCutoverStartedError("Worker replacement was attempted but readiness failed. Keep its env/authorization and inspect the container before retrying update; do not initialize new credentials.") from exc
    print("Worker deployment is healthy.")
    try:
        details = run(base + ["exec", "-T", SERVICE, "python", "-m", "comparison_slave.entrypoint", "--status"],
                      environment=environment, timeout=10, capture=True)
        print(details.strip())
    except DeploymentError:
        # Diagnostic output must not turn a healthy completed cutover into a failure.
        print("Worker is running; runtime version/settings could not be retrieved. Check Formatting service Details.")


def main(argv=None):
    # Keep the historical CLI, not a second authorization/initialization path.
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    from scripts import deploy as orchestration
    return orchestration.main(["worker", *(sys.argv[1:] if argv is None else argv)])


if __name__ == "__main__":
    raise SystemExit(main())
