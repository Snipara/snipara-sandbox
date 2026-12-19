"""Owned Docker validation jobs. No inference, shell interpolation or host fallback."""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from contextlib import suppress
from pathlib import Path
from typing import Any

from rlm.validation.artifact_readers import NODE_READER, PYTHON_READER
from rlm.validation.limits import disk_allocation, require_capabilities
from rlm.validation.models import SCHEMA, ValidationRequest
from rlm.validation.paths import canonical_system_path, secure_path
from rlm.validation.profiles import probe_script, runtime_commands
from rlm.validation.snapshot import (
    SnapshotCancelledError,
    capture_bounded,
    remove_recovered_snapshot,
)
from rlm.validation.state import StateDirectory, open_run

# Capture operator transport settings before any legacy project dotenv loading.
CONTROL_ENV = {
    key: value
    for key, value in os.environ.items()
    if key
    in {
        "PATH",
        "HOME",
        "TMPDIR",
        "LANG",
        "LC_ALL",
        "DOCKER_HOST",
        "DOCKER_CONTEXT",
        "DOCKER_CONFIG",
    }
}

LABEL = "com.snipara.sandbox.validation"
MAX_LOG = 65536
MAX_ARTIFACT_BYTES = 8 * 1024 * 1024
_ISOLATED_CONTROL = False
_FORCED_RUN_ID: str | None = None
RUN_ID = re.compile(r"^[a-f0-9]{32}$")


def docker_client() -> Any:
    """Honor Docker's selected context without loading project secrets."""
    import docker

    if CONTROL_ENV.get("DOCKER_HOST"):
        host = CONTROL_ENV["DOCKER_HOST"]
        if not host.startswith("unix://"):
            raise ValueError(
                "repository validation currently qualifies local Unix Docker sockets only"
            )
        return docker.DockerClient(base_url=host, timeout=10)
    result = subprocess.run(
        ["docker", "context", "inspect", "--format", "{{.Endpoints.docker.Host}}"],
        capture_output=True,
        text=True,
        timeout=5,
        check=True,
        env=CONTROL_ENV,
    )
    host = result.stdout.strip()
    if not host.startswith("unix://"):
        raise ValueError("repository validation currently qualifies local Unix Docker sockets only")
    return docker.DockerClient(base_url=host, timeout=10)


def redact(value: str) -> str:
    value = re.sub(
        r"(?i)((?:api[_-]?key|token|password|secret)\s*[=:]\s*)[^\s,;]+", r"\1[REDACTED]", value
    )
    return re.sub(r"(?i)(--(?:api-key|token|password|secret)\s+)[^\s]+", r"\1[REDACTED]", value)


# Scan a larger bounded prefix on failure, without raising the stored log limit.
FAILURE_SCAN = 1024 * 1024
ERROR_MARKER = re.compile(
    r"\b(?:error|fatal|fail(?:ed|ure)?|traceback|panic|enospc|no space left on device)"
    r"\b|\b\w+Error:",
    re.IGNORECASE,
)


def _record_log(receipt: dict[str, Any], output: bytes) -> bytes:
    failed = receipt["status"] == "failed"
    limit = FAILURE_SCAN if failed else MAX_LOG
    text = redact(output[:limit].decode("utf-8", errors="replace"))
    encoded = text.encode()
    receipt["logs_truncated"] = len(output) > MAX_LOG or len(encoded) > MAX_LOG
    log = encoded[:MAX_LOG]
    if failed:
        match = ERROR_MARKER.search(text)
        if match:
            start = max(text.rfind("\n", 0, match.start()) + 1, match.start() - 120)
            excerpt = text[start : start + 512].split("\n", 1)[0].strip()
            receipt["first_error"] = excerpt
            if excerpt.encode() not in log:
                suffix = b"\n[... first error ...]\n" + excerpt.encode()
                log = log[: MAX_LOG - len(suffix)] + suffix
    return log.decode("utf-8", errors="ignore").encode()


def _sample_disk(peaks: dict[str, Any], line: bytes) -> None:
    fields = line.split()
    if len(fields) != 6 or fields[-1] not in (b"/tmp", b"/work", b"/dev/shm"):
        return
    if not all(value.isdigit() and len(value) <= 12 for value in fields[1:4]):
        return
    capacity, used, available = (int(value) * 1024 for value in fields[1:4])
    mount = fields[-1].decode()
    if capacity > 0 and used <= capacity and used >= peaks.get(mount, {}).get("peak_bytes", 0):
        peaks[mount] = {"peak_bytes": used, "capacity_bytes": capacity, "full": available == 0}


def _observe_disk(client: Any, container_id: str, peaks: dict[str, Any]) -> None:
    """Stream mount samples out of band so a full tmpfs cannot erase the observation."""
    script = "while df -Pk /tmp /work /dev/shm; do sleep 0.2 || break; done"
    try:
        job = client.api.exec_create(container_id, ["/bin/sh", "-c", script], stderr=False)
        stream = client.api.exec_start(job["Id"], stream=True)
        pending = b""
        try:
            for chunk in stream:
                lines = (pending + chunk).split(b"\n")
                pending = lines.pop()
                if len(pending) > 1024:
                    break
                for line in lines:
                    _sample_disk(peaks, line)
        finally:
            stream.close()
    except Exception:
        # Removal ends the stream. Missing utilities or samples cannot decide a run.
        return


def redact_argv(argv: list[str]) -> list[str]:
    display = []
    secret_next = False
    for value in argv:
        display.append("[REDACTED]" if secret_next else redact(value))
        secret_next = value.lower() in {"--token", "--api-key", "--password", "--secret"}
    return display


def canonical(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def request_hash(request: ValidationRequest) -> str:
    return hashlib.sha256(canonical(request.identity_payload())).hexdigest()


def _write(directory: StateDirectory, receipt: dict[str, Any]) -> None:
    directory.write("receipt.json", canonical(receipt))


def _read_receipt(directory: StateDirectory, run_id: str) -> dict[str, Any]:
    value = json.loads(directory.read("receipt.json", 8 * 1024 * 1024))
    if (
        not isinstance(value, dict)
        or value.get("schema_version") != SCHEMA
        or value.get("run_id") != run_id
    ):
        raise ValueError("receipt schema or run identity mismatch")
    return value


OUTPUT_TAIL_CHARS = 2000


def with_output_tail(value: dict[str, Any], store: Path) -> dict[str, Any]:
    """Add the end of the run's log to a response, read from the evidence store.

    Response-only: the persisted receipt is untouched, so its verification is unchanged. A
    caller sees why a command failed without opening ``output.log`` itself. Nothing is added
    when the run has no log (a refused or still running run, or a missing store).
    """
    run_id = value.get("run_id")
    if not isinstance(run_id, str) or not RUN_ID.fullmatch(run_id):
        return value
    try:
        with open_run(store, run_id) as directory:
            if not directory.exists("output.log"):
                return value
            text = directory.read("output.log", MAX_LOG).decode("utf-8", errors="replace")
    except (OSError, ValueError):
        return value
    return {
        **value,
        "output_tail": text[-OUTPUT_TAIL_CHARS:],
        "output_tail_truncated": len(text) > OUTPUT_TAIL_CHARS,
    }


def read_run(store: Path, run_id: str) -> dict[str, Any]:
    if not RUN_ID.fullmatch(run_id):
        raise ValueError("invalid run id")
    with open_run(store, run_id) as directory:
        return _read_receipt(directory, run_id)


class _Phases:
    """Bounded fixed-name elapsed metrics, never command output or source paths."""

    def __init__(self, report: dict[str, Any]) -> None:
        self.report = report
        self.previous = time.monotonic()
        self.started = self.previous - report.get("duration_ms", 0) / 1000
        self.stage = ""
        report.setdefault("timings_ms", {})

    def enter(self, stage: str) -> None:
        now = time.monotonic()
        if self.stage:
            self.report["timings_ms"][self.stage] = max(0, int((now - self.previous) * 1000))
        self.stage = stage
        self.previous = now
        self.report["stage"] = stage

    def finish(self) -> None:
        self.enter("complete")
        self.report["duration_ms"] = max(0, int((time.monotonic() - self.started) * 1000))


def readiness(
    request: ValidationRequest,
    *,
    client: Any = None,
    workspace_fd: int | None = None,
    cancel_event: threading.Event | None = None,
    probe_timeout_seconds: int = 30,
) -> dict[str, Any]:
    """Current structural readiness only; no source capture or probe container."""
    if type(probe_timeout_seconds) is not int or not 1 <= probe_timeout_seconds <= 60:
        raise ValueError("probe_timeout_seconds must be an integer from 1 to 60")
    if client is None and not _ISOLATED_CONTROL:
        control_started = time.monotonic()
        try:
            return _control_call(
                "readiness",
                request=request,
                workspace_fd=workspace_fd,
                cancel_event=cancel_event,
                timeout_override=probe_timeout_seconds,
                probe_timeout_seconds=probe_timeout_seconds,
            )
        except TimeoutError:
            elapsed = max(0, int((time.monotonic() - control_started) * 1000))
            return {
                "schema_version": SCHEMA,
                "status": "unavailable",
                "backend": "docker",
                "ready": False,
                "stage": "readiness_control",
                "reason_code": "readiness_timeout",
                "reason": "Readiness deadline exceeded.",
                "next_action": "inspect_docker_and_retry_gate",
                "requirements_qualified": False,
                "source_snapshot_verified": False,
                "timings_ms": {"readiness_control": elapsed},
                "duration_ms": elapsed,
            }
    report: dict[str, Any] = {
        "schema_version": SCHEMA,
        "status": "unavailable",
        "backend": "docker",
        "ready": False,
        "profile": request.profile,
        "readiness_level": "structural",
        "requirements_qualified": False,
        "source_snapshot_verified": False,
        "qualification_required": [
            "immutable_source_snapshot",
            "in_container_requirements",
            "execution_and_cleanup",
        ],
    }
    phases = _Phases(report)
    owned = client is None
    try:
        phases.enter("workspace_structure")
        from rlm.validation.snapshot import pin_directory

        fd = (
            os.dup(workspace_fd)
            if workspace_fd is not None
            else pin_directory(canonical_system_path(Path(request.workspace)))
        )
        try:
            current = os.dup(fd)
            try:
                for part in Path(request.cwd).parts:
                    if part == ".":
                        continue
                    child = os.open(
                        part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=current
                    )
                    os.close(current)
                    current = child
            finally:
                os.close(current)
        finally:
            os.close(fd)
        if cancel_event is not None and cancel_event.is_set():
            raise SnapshotCancelledError("readiness cancelled")
        phases.enter("docker_ping")
        client = client or docker_client()
        client.ping()
        phases.enter("image_lookup")
        image = client.images.get(request.image)
        report["image_id"] = image.id
        if image.attrs.get("Config", {}).get("Volumes"):
            raise ValueError("image-declared volumes bypass validation disk limits")
        phases.enter("enforcement_capability")
        report["enforced_capabilities"] = require_capabilities(client)
        report.update(
            status="ready", ready=True, next_action="run_in_container_to_qualify_requirements"
        )
    except Exception as error:
        codes = {
            "workspace_structure": ("workspace_invalid", "review_workspace_and_cwd"),
            "docker_ping": ("docker_unavailable", "start_or_configure_local_docker"),
            "image_lookup": ("dependency_image_unavailable", "select_a_prepared_dependency_image"),
            "enforcement_capability": (
                "enforcement_unsupported",
                "use_supported_local_linux_docker",
            ),
        }
        code, action = codes.get(phases.stage, ("readiness_error", "inspect_diagnostic"))
        if isinstance(error, FileNotFoundError) and phases.stage == "docker_ping":
            code, action = "docker_tool_missing", "configure_docker_tool"
        report.update(reason_code=code, reason=redact(str(error))[:2000], next_action=action)
    finally:
        failed_stage = phases.stage
        phases.finish()
        if not report["ready"]:
            report["stage"] = failed_stage
        if owned and client is not None:
            client.close()
    return report


def diagnose(
    request: ValidationRequest,
    *,
    client: Any = None,
    workspace_fd: int | None = None,
    cancel_event: threading.Event | None = None,
    probe_timeout_seconds: int = 30,
) -> dict[str, Any]:
    """Explicit deeper probe; gate uses readiness without launching this container."""
    if type(probe_timeout_seconds) is not int or not 1 <= probe_timeout_seconds <= 60:
        raise ValueError("probe_timeout_seconds must be an integer from 1 to 60")
    if client is None and not _ISOLATED_CONTROL:
        control_started = time.monotonic()
        try:
            return _control_call(
                "diagnose",
                request=request,
                workspace_fd=workspace_fd,
                cancel_event=cancel_event,
                timeout_override=probe_timeout_seconds + 20,
                probe_timeout_seconds=probe_timeout_seconds,
            )
        except TimeoutError:
            elapsed = max(0, int((time.monotonic() - control_started) * 1000))
            return {
                "schema_version": SCHEMA,
                "status": "unavailable",
                "backend": "docker",
                "ready": False,
                "stage": "capability_probe",
                "reason_code": "capability_probe_timeout",
                "reason": "Capability probe exceeded its bounded control/cleanup deadline.",
                "requirements_qualified": False,
                "next_action": "inspect_original_probe_cleanup_evidence",
                "timings_ms": {"capability_probe": elapsed},
                "duration_ms": elapsed,
            }
    owned = client is None
    report = readiness(request, client=client, workspace_fd=workspace_fd, cancel_event=cancel_event)
    if not report["ready"]:
        return report
    client = client or docker_client()
    phases = _Phases(report)
    try:
        phases.enter("capability_probe")
        with tempfile.TemporaryDirectory(prefix="snipara-diagnose-") as folder:
            directory = Path(folder).resolve()
            project = directory / "project"
            project.mkdir()
            probe = request.model_copy(
                update={
                    "workspace": str(project),
                    "argv": ["true"],
                    "cwd": ".",
                    "artifacts": [],
                    "timeout_seconds": probe_timeout_seconds,
                    "requirements": request.requirements.model_copy(
                        update={
                            "commands": list(
                                dict.fromkeys(
                                    [*request.requirements.commands, *runtime_commands(request)]
                                )
                            )
                        }
                    ),
                }
            )
            checked = run(probe, directory / "runs", client=client, cancel_event=cancel_event)
            qualified = checked["status"] == "passed" and checked.get("cleanup_complete") is True
            report.update(
                status="ready" if qualified else "incompatible",
                ready=qualified,
                requirements_qualified=qualified,
                readiness_level="requirements_probe",
                runtime_versions=checked.get("runtime_versions", ""),
                probe_status=checked["status"],
                probe_cleanup_complete=checked.get("cleanup_complete"),
            )
            if not qualified:
                report.update(
                    reason_code="probe_cleanup_failed"
                    if checked.get("cleanup_complete") is not True
                    else "capability_probe_timeout"
                    if checked["status"] == "timeout"
                    else "requirements_unsatisfied",
                    reason=checked.get(
                        "error", checked.get("runtime_versions", "Requirements probe failed.")
                    ),
                    next_action="inspect_probe_evidence",
                )
    except Exception as error:
        report.update(
            status="incompatible",
            ready=False,
            reason_code="capability_probe_error",
            reason=redact(str(error))[:2000],
            next_action="inspect_probe_evidence",
        )
    finally:
        phases.finish()
        if not report["ready"]:
            report["stage"] = "capability_probe"
        if owned:
            client.close()
    return report


def _owned_container(client: Any, receipt: dict[str, Any]) -> Any:
    container = client.containers.get(receipt["container_id"])
    if container.labels.get(LABEL) != receipt["run_id"]:
        raise ValueError("container ownership mismatch")
    return container


def cancel(store: Path, run_id: str, *, client: Any = None) -> dict[str, Any]:
    if client is None and not _ISOLATED_CONTROL:
        return _control_call("cancel", store=store, run_id=run_id)
    if not RUN_ID.fullmatch(run_id):
        raise ValueError("invalid run id")
    with open_run(store, run_id) as directory:
        receipt = _read_receipt(directory, run_id)
        if receipt["status"] not in {"preparing", "running"}:
            return {"run_id": run_id, "cancel_requested": False, "status": receipt["status"]}
        directory.write("cancel-requested", b"")
        if receipt["status"] == "preparing":
            return {"run_id": run_id, "cancel_requested": True, "status": "preparing"}
        owned = client is None
        try:
            client = client or docker_client()
            try:
                container = _owned_container(client, receipt)
                container.kill()
            except Exception as error:
                from docker.errors import APIError, NotFound

                if isinstance(error, NotFound) or (
                    isinstance(error, APIError) and error.status_code == 409
                ):
                    return {
                        "run_id": run_id,
                        "cancel_requested": True,
                        "live_stop": "already_stopped",
                    }
                raise
            return {"run_id": run_id, "cancel_requested": True}
        finally:
            if owned and client is not None:
                client.close()


def _read_file_direct(
    container: Any,
    root: str,
    relative: str,
    profile: str,
    client: Any,
    limit: int,
    *,
    truncate: bool = False,
) -> bytes:
    arguments = [root, relative, str(limit), "truncate" if truncate else "complete"]
    argv = (
        ["node", "-e", NODE_READER, *arguments]
        if profile == "node"
        else ["python", "-I", "-c", PYTHON_READER, *arguments]
    )
    collector_env = {
        "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
        "NODE_OPTIONS": "",
        "NODE_PATH": "",
        "PYTHONPATH": "",
        "PYTHONHOME": "",
        "PYTHONSTARTUP": "",
        "LD_PRELOAD": "",
        "LD_LIBRARY_PATH": "",
        "LD_AUDIT": "",
    }
    execution = client.api.exec_create(
        container.id, argv, stdout=True, stderr=False, environment=collector_env
    )["Id"]
    stream = client.api.exec_start(execution, stream=True)
    data = bytearray()
    try:
        for chunk in stream:
            data.extend(chunk)
            if len(data) > limit + int(truncate):
                raise ValueError("file export exceeds byte budget")
    finally:
        with suppress(OSError):
            stream.close()
    state = client.api.exec_inspect(execution)
    if state.get("Running") or state.get("ExitCode") != 0:
        raise ValueError("requested file could not be safely exported: " + relative)
    return bytes(data)


def _read_file(
    container: Any,
    root: str,
    relative: str,
    profile: str,
    client: Any,
    limit: int,
    *,
    truncate: bool = False,
    deadline: float,
    cancelled: Any,
) -> bytes:
    """Keep daemon stream stalls in a killable helper, independent of container kill."""
    script = "import sys,json; sys.path.insert(0,sys.argv[1]); from rlm.validation.runner import docker_client,_read_file_direct; from rlm.validation.snapshot import _watch_owner; _watch_owner(int(sys.argv[8]),float(sys.argv[9])); c=docker_client(); v=_read_file_direct(c.containers.get(sys.argv[2]),sys.argv[3],sys.argv[4],sys.argv[5],c,int(sys.argv[6]),truncate=sys.argv[7]=='1'); sys.stdout.buffer.write(v); c.close()"
    read_fd, write_fd = os.pipe()
    process = None
    try:
        with tempfile.TemporaryFile() as output, tempfile.TemporaryFile() as errors:
            process = subprocess.Popen(
                [
                    sys.executable,
                    "-I",
                    "-c",
                    script,
                    str(Path(__file__).resolve().parents[2]),
                    container.id,
                    root,
                    relative,
                    profile,
                    str(limit),
                    "1" if truncate else "0",
                    str(read_fd),
                    str(deadline),
                ],
                env=CONTROL_ENV,
                pass_fds=(read_fd,),
                stdout=output,
                stderr=errors,
            )
            while process.poll() is None:
                if cancelled():
                    raise SnapshotCancelledError("collection cancelled")
                if time.monotonic() >= deadline:
                    raise TimeoutError("collection deadline exceeded")
                if output.tell() > limit + int(truncate):
                    raise ValueError("file export exceeds byte budget")
                time.sleep(0.02)
            if process.returncode:
                errors.seek(0)
                raise ValueError(
                    "collection helper refused export: "
                    + errors.read(2048).decode("utf-8", errors="replace")
                )
            output.seek(0)
            data = output.read(limit + 2)
            if len(data) > limit + int(truncate):
                raise ValueError("file export exceeds byte budget")
            return data
    finally:
        if process is not None:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=5)
        os.close(read_fd)
        os.close(write_fd)


def _collect(
    container: Any,
    directory: StateDirectory,
    paths: list[str],
    profile: str,
    client: Any,
    *,
    deadline: float,
    cancelled: Any,
) -> list[dict[str, Any]]:
    artifacts = []
    total = 0
    for index, relative in enumerate(paths):
        data = _read_file(
            container,
            "/work",
            relative,
            profile,
            client,
            MAX_ARTIFACT_BYTES - total,
            deadline=deadline,
            cancelled=cancelled,
        )
        total += len(data)
        name = f"artifact-{index}-0"
        directory.write(name, data)
        artifacts.append(
            {
                "requested_path": relative,
                "name": name,
                "sha256": hashlib.sha256(data).hexdigest(),
                "size": len(data),
            }
        )
    return artifacts


def _execute(container: Any, client: Any, argv: list[str], deadline: float, cancelled: Any) -> int:
    if cancelled():
        raise SnapshotCancelledError("job cancelled before dispatch")
    if time.monotonic() >= deadline:
        raise TimeoutError("job deadline exceeded before dispatch")
    execution = client.api.exec_create(container.id, argv)["Id"]
    client.api.exec_start(execution, detach=True)
    while True:
        if cancelled():
            raise SnapshotCancelledError("job cancelled")
        if time.monotonic() >= deadline:
            raise TimeoutError("job deadline exceeded")
        state = client.api.exec_inspect(execution)
        if not state["Running"]:
            return int(state["ExitCode"])
        time.sleep(0.05)


def run(
    request: ValidationRequest,
    store: Path,
    *,
    client: Any = None,
    cancel_event: threading.Event | None = None,
    workspace_fd: int | None = None,
) -> dict[str, Any]:
    """Run a snapshot once, with explicit lifecycle ownership and durable evidence."""
    if client is None and not _ISOLATED_CONTROL:
        return _control_call(
            "run",
            request=request,
            store=store,
            workspace_fd=workspace_fd,
            cancel_event=cancel_event,
        )
    store = secure_path(store)
    project = canonical_system_path(Path(request.workspace))
    resolved_store = store.resolve()
    if resolved_store == project or (
        resolved_store.is_relative_to(project)
        and resolved_store.relative_to(project).parts[0] != ".snipara"
    ):
        raise ValueError("store inside workspace must be under excluded .snipara directory")
    state_root = StateDirectory.open(store, create=True)
    run_id = _FORCED_RUN_ID or uuid.uuid4().hex
    try:
        directory = state_root.child(run_id, create=True)
    finally:
        state_root.close()
    owner_lock = directory.acquire_owner()
    receipt: dict[str, Any] = {
        "schema_version": SCHEMA,
        "run_id": run_id,
        "backend": "docker",
        "authority": "local_runtime_observed",
        "status": "preparing",
        "request_sha256": request_hash(request),
        "command_sha256": hashlib.sha256(canonical(request.argv)).hexdigest(),
        "argv": redact_argv(request.argv),
        "cwd": request.cwd,
        "artifacts": [],
        "cleanup_complete": False,
        "started_at": time.time(),
        "owner_pid": os.getpid(),
    }
    try:
        _write(directory, receipt)
    except BaseException:
        os.close(owner_lock)
        directory.close()
        raise
    container = None
    owned = client is None
    started = time.monotonic()
    deadline = started + request.timeout_seconds
    phases = _Phases(receipt)
    monitor_stop = threading.Event()
    abort: dict[str, str] = {}

    def monitor() -> None:
        while not monitor_stop.wait(0.05):
            try:
                reason = (
                    "cancelled"
                    if (
                        directory.exists("cancel-requested")
                        or (cancel_event is not None and cancel_event.is_set())
                    )
                    else ("timeout" if time.monotonic() >= deadline else "")
                )
            except Exception:
                reason = "error"
            if reason:
                abort["reason"] = reason
                if container is not None:
                    try:
                        container.kill()
                    except Exception:
                        pass
                    return

    sampler = None
    peaks: dict[str, Any] = {}
    watcher = threading.Thread(target=monitor, daemon=True)
    try:
        watcher.start()
    except BaseException:
        os.close(owner_lock)
        directory.close()
        raise
    try:
        phases.enter("docker_readiness")
        client = client or docker_client()
        client.ping()
        receipt["enforced_capabilities"] = require_capabilities(client)
        disk = disk_allocation(request)
        receipt["limits"] = {
            "cpus": request.cpus,
            "memory_mb": request.memory_mb,
            "pids": request.pids,
            "disk": disk,
            "timeout_seconds": request.timeout_seconds,
        }
        phases.enter("image_lookup")
        image = client.images.get(request.image)
        receipt["image_id"] = image.id
        if image.attrs.get("Config", {}).get("Volumes"):
            raise ValueError("image-declared volumes bypass validation disk limits")
        with tempfile.TemporaryDirectory(prefix="snipara-validation-" + run_id + "-") as temporary:
            snapshot = Path(temporary)
            snapshot.chmod(0o755)
            receipt["snapshot_path"] = str(snapshot.resolve())
            _write(directory, receipt)
            phases.enter("source_snapshot")
            receipt["snapshot"] = capture_bounded(
                Path(request.workspace),
                snapshot,
                deadline=deadline,
                exclude=request.exclude,
                cancelled=lambda: (
                    directory.exists("cancel-requested")
                    or (cancel_event is not None and cancel_event.is_set())
                ),
                workspace_fd=workspace_fd,
            )
            if not (snapshot / request.cwd).is_dir():
                raise ValueError("cwd missing from snapshot")
            if directory.exists("cancel-requested") or (
                cancel_event is not None and cancel_event.is_set()
            ):
                raise SnapshotCancelledError("job cancelled during preparation")
            if abort:
                raise TimeoutError("validation budget expired during preparation")
            # Fixed bootstrap receives positional argv; user strings are never interpolated.
            bootstrap = 'cp -R /input/. /work/ && cd "$1" && shift && exec "$@" > /tmp/validation-output 2>&1'
            phases.enter("container_start")
            container = client.containers.create(
                image.id,
                init=True,
                command=["sleep", str(request.timeout_seconds + 15)],
                name="snipara-validation-" + run_id,
                labels={LABEL: run_id},
                volumes={str(snapshot): {"bind": "/input", "mode": "ro"}},
                tmpfs={
                    "/work": f"rw,exec,nosuid,nodev,size={disk['workspace_mb']}m,mode=1777",
                    "/tmp": f"rw,exec,nosuid,nodev,size={disk['tmp_mb']}m,mode=1777",
                },
                read_only=True,
                user="65534:65534",
                network_disabled=True,
                cap_drop=["ALL"],
                security_opt=["no-new-privileges:true"],
                mem_limit=f"{request.memory_mb}m",
                memswap_limit=f"{request.memory_mb}m",
                nano_cpus=int(request.cpus * 1_000_000_000),
                pids_limit=request.pids,
                shm_size=disk["shm_mb"] * 1024 * 1024,
                environment={
                    "HOME": "/tmp",
                    "XDG_CACHE_HOME": "/tmp/cache",
                    "PYTHONDONTWRITEBYTECODE": "1",
                    "PYTEST_ADDOPTS": "-o cache_dir=/tmp/pytest-cache",
                },
                log_config={"Type": "json-file", "Config": {"max-size": "1m", "max-file": "1"}},
                detach=True,
            )
            receipt.update(status="running", container_id=container.id)
            _write(directory, receipt)
            container.start()

            def cancelled() -> bool:
                return directory.exists("cancel-requested") or (
                    cancel_event is not None and cancel_event.is_set()
                )

            phases.enter("requirements_probe")
            probe_code = _execute(
                container,
                client,
                ["/bin/sh", "-c", "(" + probe_script(request) + ") > /tmp/runtime-versions 2>&1"],
                deadline,
                cancelled,
            )
            receipt["probe_exit_code"] = probe_code
            try:
                versions = _read_file(
                    container,
                    "/tmp",
                    "runtime-versions",
                    request.profile,
                    client,
                    4096,
                    truncate=True,
                    deadline=deadline,
                    cancelled=cancelled,
                )
                receipt["runtime_versions"] = redact(
                    versions[:4096].decode("utf-8", errors="replace")
                )
            except ValueError:
                if probe_code == 0:
                    raise
                receipt["runtime_versions"] = "Runtime probe failed; diagnostic reader unavailable."
            if probe_code != 0:
                receipt["status"] = "environment_incompatible"
                receipt["reason_code"] = "requirements_unsatisfied"
            else:
                phases.enter("command_execution")
                sampler = threading.Thread(
                    target=_observe_disk, args=(client, container.id, peaks), daemon=True
                )
                sampler.start()
                code = _execute(
                    container,
                    client,
                    ["/bin/sh", "-c", bootstrap, "sandbox", "/work/" + request.cwd, *request.argv],
                    deadline,
                    cancelled,
                )
                receipt["exit_code"] = code
                receipt["status"] = "passed" if code == 0 else "failed"
                phases.enter("result_collection")
                try:
                    output = _read_file(
                        container,
                        "/tmp",
                        "validation-output",
                        request.profile,
                        client,
                        FAILURE_SCAN if code else MAX_LOG,
                        truncate=True,
                        deadline=deadline,
                        cancelled=cancelled,
                    )
                    final_log = _record_log(receipt, output)
                    directory.write("output.log", final_log)
                    receipt["log_sha256"] = hashlib.sha256(final_log).hexdigest()
                except Exception as error:
                    receipt["log_error"] = redact(str(error))[:2000]
                    if receipt["status"] == "passed":
                        receipt["status"] = "collection_error"
                if request.artifacts and receipt["status"] in {"passed", "failed"}:
                    try:
                        receipt["artifacts"] = _collect(
                            container,
                            directory,
                            request.artifacts,
                            request.profile,
                            client,
                            deadline=deadline,
                            cancelled=cancelled,
                        )
                    except Exception as error:
                        receipt["artifact_error"] = redact(str(error))[:2000]
                        if receipt["status"] == "passed":
                            receipt["status"] = "artifact_error"

    except (TimeoutError, SnapshotCancelledError) as error:
        receipt.update(
            status="cancelled" if isinstance(error, SnapshotCancelledError) else "timeout",
            error=str(error),
        )
    except Exception as error:
        receipt.update(
            status=abort.get("reason")
            or ("cancelled" if directory.exists("cancel-requested") else "error"),
            error=redact(str(error))[:2000],
        )
    except KeyboardInterrupt:
        receipt["status"] = "cancelled"
    finally:
        failed_stage = "command_execution" if receipt["status"] == "failed" else phases.stage
        phases.enter("cleanup")
        if container is not None:
            try:
                container.remove(force=True, v=True)
                receipt["cleanup_complete"] = True
            except Exception as error:
                receipt["cleanup_error"] = redact(str(error))[:2000]
                if receipt["status"] == "passed":
                    receipt["status"] = "cleanup_failed"
        else:
            # A failed create/inspect response may still have created the named job.
            try:
                from docker.errors import NotFound

                if client is not None:
                    try:
                        pending = client.containers.get("snipara-validation-" + run_id)
                    except NotFound:
                        pass
                    else:
                        if pending.labels.get(LABEL) != run_id:
                            raise ValueError("ambiguous creation ownership mismatch")
                        pending.remove(force=True, v=True)
                receipt["cleanup_complete"] = True
            except Exception as error:
                receipt["cleanup_complete"] = False
                receipt["cleanup_error"] = redact(str(error))[:2000]
        monitor_stop.set()
        if sampler is not None and sampler.ident is not None:
            sampler.join(timeout=1)
            if peaks:
                receipt["storage_peaks"] = peaks.copy()
        watcher.join(timeout=12)
        if abort.get("reason"):
            receipt["status"] = abort["reason"]
        phases.finish()
        if receipt["status"] != "passed":
            receipt["stage"] = (
                "cleanup" if receipt.get("cleanup_complete") is not True else failed_stage
            )
            receipt.setdefault(
                "reason_code",
                {
                    "environment_incompatible": "requirements_unsatisfied",
                    "timeout": "execution_timeout",
                    "failed": "command_failed",
                    "artifact_error": "artifact_collection_failed",
                    "collection_error": "output_collection_failed",
                    "cleanup_failed": "cleanup_failed",
                    "cancelled": "execution_cancelled",
                }.get(receipt["status"], "validation_error"),
            )
        receipt["finished_at"] = time.time()
        try:
            _write(directory, receipt)
        finally:
            os.close(owner_lock)
            directory.close()
            if owned and client is not None:
                client.close()
    return receipt


def verify(
    request: ValidationRequest,
    store: Path,
    run_id: str,
    *,
    client: Any = None,
    workspace_fd: int | None = None,
    cancel_event: threading.Event | None = None,
) -> dict[str, Any]:
    if client is None and not _ISOLATED_CONTROL:
        return _control_call(
            "verify",
            request=request,
            store=store,
            run_id=run_id,
            workspace_fd=workspace_fd,
            cancel_event=cancel_event,
        )
    if not RUN_ID.fullmatch(run_id):
        raise ValueError("invalid run id")
    with open_run(store, run_id) as directory:
        return _verify(
            request,
            directory,
            run_id,
            client=client,
            workspace_fd=workspace_fd,
            cancel_event=cancel_event,
        )


def _verify(
    request: ValidationRequest,
    store: StateDirectory,
    run_id: str,
    *,
    client: Any = None,
    workspace_fd: int | None = None,
    cancel_event: threading.Event | None = None,
) -> dict[str, Any]:
    """Revalidate historical proof, never imply a live process was restored."""
    receipt = _read_receipt(store, run_id)
    reasons = []
    if receipt["request_sha256"] != request_hash(request):
        reasons.append("request_changed")
    if (
        receipt.get("snapshot", {}).get("sha256")
        != capture_bounded(
            Path(request.workspace),
            deadline=time.monotonic() + request.timeout_seconds,
            workspace_fd=workspace_fd,
            exclude=request.exclude,
            cancelled=lambda: cancel_event is not None and cancel_event.is_set(),
        )["sha256"]
    ):
        reasons.append("snapshot_changed")
    owned = client is None
    try:
        client = client or docker_client()
        if client.images.get(request.image).id != receipt.get("image_id"):
            reasons.append("image_changed")
    finally:
        if owned and client is not None:
            client.close()
    for artifact in receipt.get("artifacts", []):
        name = artifact["name"]
        if not re.fullmatch(r"artifact-\d+-\d+", name):
            reasons.append("artifact_path_invalid")
            continue
        try:
            data = store.read(name, MAX_ARTIFACT_BYTES)
            if hashlib.sha256(data).hexdigest() != artifact["sha256"]:
                reasons.append("artifact_changed")
        except (OSError, ValueError):
            reasons.append("artifact_changed")
    try:
        log = store.read("output.log", MAX_LOG)
        if hashlib.sha256(log).hexdigest() != receipt.get("log_sha256"):
            reasons.append("log_changed")
    except (OSError, ValueError):
        reasons.append("log_changed")
    if [item.get("requested_path") for item in receipt.get("artifacts", [])] != request.artifacts:
        reasons.append("artifacts_incomplete")
    if receipt.get("status") != "passed" or receipt.get("cleanup_complete") is not True:
        reasons.append("run_not_accepted")
    return {
        "schema_version": SCHEMA,
        "run_id": run_id,
        "valid": not reasons,
        "reasons": reasons,
        "continuity": "historical_proof_only",
        "receipt": receipt,
    }


def _recover(store: StateDirectory, run_id: str, *, client: Any = None) -> dict[str, Any]:
    """Explicit recovery after owner process loss; never sweep unrelated resources."""
    receipt = _read_receipt(store, run_id)
    if receipt["status"] not in {"preparing", "running"} and receipt.get("cleanup_complete"):
        return receipt
    owned = client is None
    try:
        client = client or docker_client()
        try:
            container = client.containers.get(
                receipt.get("container_id") or "snipara-validation-" + run_id
            )
        except Exception as error:
            from docker.errors import NotFound

            if not isinstance(error, NotFound):
                raise
        else:
            if container.labels.get(LABEL) != run_id:
                raise ValueError("container ownership mismatch")
            container.remove(force=True, v=True)
        if receipt.get("snapshot_path"):
            snapshot = secure_path(Path(receipt["snapshot_path"]))
            expected_parent = Path(tempfile.gettempdir()).resolve()
            if snapshot.parent != expected_parent or not snapshot.name.startswith(
                "snipara-validation-" + run_id + "-"
            ):
                raise ValueError("snapshot recovery ownership mismatch")
            if snapshot.exists():
                remove_recovered_snapshot(snapshot)
        receipt.update(status="interrupted", cleanup_complete=True, recovered_at=time.time())
        _write(store, receipt)
        return receipt
    finally:
        if owned and client is not None:
            client.close()


def recover(store: Path, run_id: str, *, client: Any = None) -> dict[str, Any]:
    if client is None and not _ISOLATED_CONTROL:
        return _control_call("recover", store=store, run_id=run_id)
    if not RUN_ID.fullmatch(run_id):
        raise ValueError("invalid run id")
    with open_run(store, run_id) as directory:
        owner_lock = directory.acquire_owner()
        try:
            return _recover(directory, run_id, client=client)
        finally:
            os.close(owner_lock)


def _process_entry(payload: dict[str, Any], workspace_fd: int) -> dict[str, Any]:
    global _ISOLATED_CONTROL, _FORCED_RUN_ID
    _ISOLATED_CONTROL = True
    _FORCED_RUN_ID = payload.get("run_id") if payload["action"] == "run" else None
    request = (
        ValidationRequest.model_validate(payload["request"]) if payload.get("request") else None
    )
    action = payload["action"]
    if action in {"diagnose", "readiness"}:
        function = diagnose if action == "diagnose" else readiness
        return function(
            request,
            workspace_fd=workspace_fd if workspace_fd >= 0 else None,
            probe_timeout_seconds=payload.get("probe_timeout_seconds", 30),
        )
    store = Path(payload["store"])
    if action == "run":
        return run(request, store, workspace_fd=workspace_fd if workspace_fd >= 0 else None)
    if action == "verify":
        return verify(
            request,
            store,
            payload["run_id"],
            workspace_fd=workspace_fd if workspace_fd >= 0 else None,
        )
    if action == "cancel":
        return cancel(store, payload["run_id"])
    if action == "recover":
        return recover(store, payload["run_id"])
    raise ValueError("unsupported control action")


def _control_call(
    action: str,
    *,
    request: ValidationRequest | None = None,
    store: Path | None = None,
    run_id: str | None = None,
    workspace_fd: int | None = None,
    cancel_event: threading.Event | None = None,
    timeout_override: float | None = None,
    probe_timeout_seconds: int = 30,
) -> dict[str, Any]:
    """Bound the entire daemon transaction, including control and cleanup calls."""
    run_id = uuid.uuid4().hex if action == "run" else run_id
    payload = {
        "action": action,
        "probe_timeout_seconds": probe_timeout_seconds,
        "request": request.model_dump() if request else None,
        "store": str(store) if store is not None else None,
        "run_id": run_id,
    }
    # The command budget is enforced by the owner; this fixed grace also bounds cleanup.
    timeout = (
        timeout_override
        if timeout_override is not None
        else ((request.timeout_seconds + 20) if request is not None else 30)
    )
    deadline = time.monotonic() + timeout
    read_fd, write_fd = os.pipe()
    held_fd = os.dup(workspace_fd) if workspace_fd is not None else -1
    process = None
    script = "import sys,json; sys.path.insert(0,sys.argv[1]); from rlm.validation.runner import _process_entry; from rlm.validation.snapshot import _watch_owner; _watch_owner(int(sys.argv[3]),float(sys.argv[4])); v=_process_entry(json.loads(sys.argv[2]),int(sys.argv[5])); json.dump(v,sys.stdout)"
    interrupted = ""
    try:
        with tempfile.TemporaryFile() as output, tempfile.TemporaryFile() as errors:
            process = subprocess.Popen(
                [
                    sys.executable,
                    "-I",
                    "-c",
                    script,
                    str(Path(__file__).resolve().parents[2]),
                    json.dumps(payload),
                    str(read_fd),
                    str(deadline),
                    str(held_fd),
                ],
                env=CONTROL_ENV,
                pass_fds=(read_fd, *((held_fd,) if held_fd >= 0 else ())),
                stdout=output,
                stderr=errors,
            )
            while process.poll() is None:
                if cancel_event is not None and cancel_event.is_set():
                    interrupted = "cancelled"
                    break
                if time.monotonic() >= deadline:
                    interrupted = "timeout"
                    break
                if output.tell() > 8 * 1024 * 1024:
                    interrupted = "error"
                    break
                time.sleep(0.02)
            if interrupted:
                process.kill()
                process.wait(timeout=5)
            elif process.returncode == 0:
                output.seek(0)
                return json.load(output)
            elif process.returncode in {124, 125}:
                interrupted = "timeout"
            else:
                errors.seek(0)
                raise ValueError(
                    "isolated control operation failed: "
                    + redact(errors.read(2048).decode("utf-8", errors="replace"))
                )
    finally:
        if process is not None:
            if process.poll() is None:
                process.kill()
            process.wait(timeout=5)
        os.close(read_fd)
        os.close(write_fd)
        if held_fd >= 0:
            os.close(held_fd)
    if action == "run" and store is not None and run_id is not None:
        try:
            receipt = read_run(store, run_id)
        except FileNotFoundError:
            receipt = {"schema_version": SCHEMA, "run_id": run_id, "backend": "docker"}
        receipt["cleanup_complete"] = False
        if receipt.get("status"):
            try:
                recovered = _control_call(
                    "recover", store=store, run_id=run_id, timeout_override=min(10, timeout)
                )
                receipt.update(recovered)
            except (ValueError, TimeoutError, OSError):
                pass
        receipt.update(
            status=interrupted,
            error="control owner interrupted; inspect cleanup_complete and recover explicitly if false",
        )
        with StateDirectory.open(store, create=True) as root:
            try:
                directory = root.child(run_id)
            except FileNotFoundError:
                directory = root.child(run_id, create=True)
            with directory:
                _write(directory, receipt)
        return receipt
    raise TimeoutError("control operation interrupted: " + interrupted)
