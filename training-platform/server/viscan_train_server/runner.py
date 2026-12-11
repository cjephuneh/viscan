"""Runs queued jobs one at a time, each in its own GPU container.

The trainer's code never sees the Docker socket. It gets:
  /workspace  its uploaded code (writable copy)
  /data       the chosen dataset, read-only
  /outputs    everything written here can be downloaded afterwards
  /cache      shared Hugging Face and pip caches, so models download once
"""

from __future__ import annotations

import logging
import shlex
import threading
import time
from pathlib import Path
from typing import Any

from . import store as st

log = logging.getLogger("viscan_train.runner")

LABEL = "viscan-train.job"


def build_script(spec: dict[str, Any]) -> str:
    entry = spec["entry"]
    argv = [entry, *spec.get("args", [])]
    launcher = "python -u" if entry.endswith(".py") else "bash"
    shown = " ".join(shlex.quote(a) for a in argv)
    return "\n".join([
        "set -e",
        "cd /workspace",
        'if [ -f requirements.txt ]; then',
        '  echo "[viscan] installing requirements.txt"',
        "  pip install --quiet --root-user-action=ignore -r requirements.txt",
        "fi",
        f"echo {shlex.quote('[viscan] running ' + shown)}",
        f"exec {launcher} {shown}",
    ])


class Runner(threading.Thread):
    def __init__(self, store: st.Store, root: Path, image: str, mem_limit: str = "12g",
                 shm_size: str = "2g", poll_seconds: float = 2.0):
        super().__init__(name="viscan-train-runner", daemon=True)
        self.store = store
        self.root = root
        self.image = image
        self.mem_limit = mem_limit
        self.shm_size = shm_size
        self.poll_seconds = poll_seconds
        self._stop_event = threading.Event()
        self.current: str | None = None
        self.alive_at: float | None = None
        self.client: Any = None

    def stop(self) -> None:
        self._stop_event.set()

    # ---- main loop ----------------------------------------------------------
    def run(self) -> None:
        import docker

        self.client = docker.from_env()
        self._reconcile()
        while not self._stop_event.is_set():
            self.alive_at = time.time()
            job = self.store.claim_next()
            if job is None:
                self._stop_event.wait(self.poll_seconds)
                continue
            self.current = job["id"]
            try:
                self._run_job(job)
            except Exception as exc:  # noqa: BLE001 - one bad job must not stop the runner
                log.exception("job %s failed to run", job["id"])
                self._append(job["id"], f"\n[viscan] could not run the job: {exc}\n")
                self.store.finish(job["id"], st.FAILED, error=f"Could not run the job: {exc}")
            finally:
                self.current = None

    def _reconcile(self) -> None:
        for container in self.client.containers.list(all=True, filters={"label": LABEL}):
            log.warning("removing leftover job container %s", container.name)
            container.remove(force=True)
        for job_id in self.store.fail_unfinished("The training server restarted during this run."):
            self._append(job_id, "\n[viscan] the training server restarted; this run was stopped.\n")

    def _job_dir(self, job_id: str) -> Path:
        return self.root / "jobs" / job_id

    def _append(self, job_id: str, text: str) -> None:
        path = self._job_dir(job_id) / "job.log"
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "ab") as fh:
            fh.write(text.encode())

    def _ensure_image(self, image: str) -> None:
        import docker

        try:
            self.client.images.get(image)
        except docker.errors.ImageNotFound:
            self.client.images.pull(image)

    def _run_job(self, job: dict[str, Any]) -> None:
        import docker

        job_id = job["id"]
        spec = job["spec"]
        jdir = self._job_dir(job_id)
        outputs = jdir / "outputs"
        outputs.mkdir(parents=True, exist_ok=True)
        cache = self.root / "cache"
        (cache / "hf").mkdir(parents=True, exist_ok=True)
        (cache / "pip").mkdir(parents=True, exist_ok=True)

        volumes = {
            str(jdir / "code"): {"bind": "/workspace", "mode": "rw"},
            str(outputs): {"bind": "/outputs", "mode": "rw"},
            str(cache): {"bind": "/cache", "mode": "rw"},
        }
        dataset = spec.get("dataset")
        if dataset:
            volumes[str(self.root / "datasets" / dataset["name"] / dataset["version"])] = {
                "bind": "/data", "mode": "ro",
            }
        env = dict(spec.get("env") or {})
        env.update({
            "VISCAN_JOB_ID": job_id,
            "VISCAN_DATA_DIR": "/data",
            "VISCAN_OUTPUT_DIR": "/outputs",
            "HF_HOME": "/cache/hf",
            "PIP_CACHE_DIR": "/cache/pip",
            "PYTHONUNBUFFERED": "1",
        })
        if spec.get("base_model"):
            env["VISCAN_BASE_MODEL"] = spec["base_model"]
        device_requests = None
        if int(spec.get("gpus", 1)) > 0:
            device_requests = [docker.types.DeviceRequest(count=-1, capabilities=[["gpu"]])]

        image = spec.get("image") or self.image
        self._append(job_id, f"[viscan] job {job_id} by {job['owner']} on image {image}\n")
        self._ensure_image(image)

        container = self.client.containers.run(
            image,
            ["bash", "-lc", build_script(spec)],
            detach=True,
            name=f"vt-{job_id}",
            labels={LABEL: job_id},
            volumes=volumes,
            environment=env,
            working_dir="/workspace",
            shm_size=self.shm_size,
            mem_limit=self.mem_limit,
            device_requests=device_requests,
            security_opt=["no-new-privileges"],
        )
        self.store.mark_running(job_id)

        def pump() -> None:
            with open(jdir / "job.log", "ab") as fh:
                for chunk in container.logs(stream=True, follow=True):
                    fh.write(chunk)
                    fh.flush()

        pumper = threading.Thread(target=pump, daemon=True)
        pumper.start()

        deadline = time.time() + float(spec.get("max_hours", 6)) * 3600
        forced: str | None = None
        while True:
            container.reload()
            if container.status in ("exited", "dead"):
                break
            if self._stop_event.is_set():
                return  # left running; the next start marks it failed and removes it
            current = self.store.get_job(job_id) or {}
            if current.get("cancel_requested"):
                forced = st.CANCELLED
                container.kill()
                break
            if time.time() > deadline:
                forced = st.TIMED_OUT
                container.kill()
                break
            self._stop_event.wait(self.poll_seconds)

        result = container.wait(timeout=120)
        code = int(result.get("StatusCode", -1))
        pumper.join(timeout=15)
        container.reload()
        oom = bool(container.attrs.get("State", {}).get("OOMKilled"))

        if forced == st.CANCELLED:
            status, error = st.CANCELLED, "Cancelled by request."
        elif forced == st.TIMED_OUT:
            status, error = st.TIMED_OUT, f"Stopped after max_hours={spec.get('max_hours')}."
        elif code == 0:
            status, error = st.SUCCEEDED, None
        else:
            status = st.FAILED
            error = "Out of memory: the job used more RAM than allowed." if oom else f"Exit code {code}."
        self._append(job_id, f"\n[viscan] {status}" + (f": {error}" if error else "") + "\n")
        self.store.finish(job_id, status, exit_code=code, error=error)
        container.remove(force=True)
