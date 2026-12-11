"""VIScan training API. Trainers send code and settings; the runner trains on the GPU.

  uvicorn --factory viscan_train_server.main:create_app --host 0.0.0.0 --port 8700
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import tarfile
import tempfile
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, File, Form, Header, HTTPException, UploadFile
from fastapi.responses import FileResponse, HTMLResponse
from starlette.background import BackgroundTask

from . import store as st
from .runner import Runner

NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")
ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
RESERVED_ENV = ("VISCAN_", "HF_HOME", "PIP_CACHE_DIR", "NVIDIA_", "CUDA_VISIBLE")
STATIC = Path(__file__).resolve().parent / "static"


def _mb(name: str, default: int) -> int:
    return int(os.environ.get(name, default)) * 1024 * 1024


def safe_extract(archive: Path, dest: Path, max_bytes: int) -> None:
    with tarfile.open(archive, "r:*") as tf:
        total = 0
        for member in tf.getmembers():
            total += max(member.size, 0)
            if total > max_bytes:
                raise ValueError(f"Archive unpacks to more than {max_bytes // (1024 * 1024)} MB.")
        dest.mkdir(parents=True, exist_ok=True)
        tf.extractall(dest, filter="data")


async def _save_upload(upload: UploadFile, target: Path, max_bytes: int) -> None:
    size = 0
    with open(target, "wb") as fh:
        while chunk := await upload.read(1024 * 1024):
            size += len(chunk)
            if size > max_bytes:
                raise HTTPException(413, f"Upload is larger than {max_bytes // (1024 * 1024)} MB.")
            fh.write(chunk)


def normalise_args(raw: Any) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, list):
        return [str(a) for a in raw]
    if isinstance(raw, dict):
        argv: list[str] = []
        for key, value in raw.items():
            if not re.match(r"^[A-Za-z0-9][A-Za-z0-9_-]*$", str(key)):
                raise HTTPException(422, f"Bad argument name: {key!r}")
            if value is True:
                argv.append(f"--{key}")
            elif value is False or value is None:
                continue
            else:
                argv += [f"--{key}", str(value)]
        return argv
    raise HTTPException(422, "args must be a list or an object.")


def create_app(root: Path | None = None, start_runner: bool | None = None) -> FastAPI:
    logging.basicConfig(level=logging.INFO)
    root = Path(root or os.environ.get("VT_DATA_ROOT", "/srv/viscan-train"))
    for sub in ("jobs", "datasets", "cache"):
        (root / sub).mkdir(parents=True, exist_ok=True)
    store = st.Store(root / "state.db")
    image = os.environ.get("VT_JOB_IMAGE", "viscan-train-base:latest")
    wheels = Path(os.environ.get("VT_WHEELS_DIR", "/app/wheels"))
    max_bundle = _mb("VT_MAX_BUNDLE_MB", 200)
    max_dataset = _mb("VT_MAX_DATASET_MB", 20000)
    max_hours_limit = float(os.environ.get("VT_MAX_HOURS", 48))
    if start_runner is None:
        start_runner = os.environ.get("VT_RUNNER", "1") == "1"
    runner = Runner(store, root, image, mem_limit=os.environ.get("VT_JOB_MEM_LIMIT", "12g"))

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        if start_runner:
            runner.start()
        yield
        runner.stop()

    app = FastAPI(title="VIScan training API", version="0.1.0", lifespan=lifespan)
    app.state.store = store
    app.state.root = root

    def user(authorization: str | None = Header(None)) -> dict[str, Any]:
        if not authorization or not authorization.startswith("Bearer "):
            raise HTTPException(401, "Send 'Authorization: Bearer <token>'. Ask the admin for a token.")
        owner = store.token_owner(authorization[7:].strip())
        if owner is None:
            raise HTTPException(401, "This token is unknown or was revoked.")
        return owner

    def admin(who: dict = Depends(user)) -> dict[str, Any]:
        if not who["admin"]:
            raise HTTPException(403, "Only an admin token can do this.")
        return who

    def job_or_404(job_id: str) -> dict[str, Any]:
        job = store.get_job(job_id)
        if job is None:
            raise HTTPException(404, f"No job {job_id}.")
        return job

    def dataset_versions(name: str) -> list[str]:
        folder = root / "datasets" / name
        return sorted(p.name for p in folder.iterdir() if p.is_dir()) if folder.is_dir() else []

    def resolve_dataset(ref: str) -> dict[str, str]:
        name, _, version = ref.partition(":")
        if not NAME_RE.match(name) or (version and not NAME_RE.match(version)):
            raise HTTPException(422, f"Bad dataset name {ref!r}. Use name or name:version.")
        versions = dataset_versions(name)
        if not versions:
            raise HTTPException(422, f"No dataset {name!r}. See GET /v1/datasets.")
        version = version or versions[-1]
        if version not in versions:
            raise HTTPException(422, f"Dataset {name!r} has no version {version!r}. Versions: {versions}.")
        return {"name": name, "version": version}

    # ---- public -------------------------------------------------------------
    @app.get("/", response_class=HTMLResponse)
    def dashboard() -> str:
        return (STATIC / "index.html").read_text()

    @app.get("/v1/health")
    def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "runner": "running" if runner.is_alive() else "stopped",
            "current_job": runner.current,
            "jobs": store.counts(),
        }

    @app.get("/sdk/{filename}")
    def sdk_wheel(filename: str):
        path = (wheels / filename).resolve()
        if not filename.endswith(".whl") or path.parent != wheels.resolve() or not path.is_file():
            raise HTTPException(404, "No such SDK file.")
        return FileResponse(path, filename=filename)

    @app.get("/sdk")
    def sdk_index() -> dict[str, Any]:
        files = sorted(p.name for p in wheels.glob("*.whl")) if wheels.is_dir() else []
        return {"wheels": files, "install": f"pip install <server>/sdk/{files[-1]}" if files else None}

    # ---- trainer ------------------------------------------------------------
    @app.get("/v1/me")
    def me(who: dict = Depends(user)) -> dict[str, Any]:
        return who

    @app.get("/v1/datasets")
    def datasets(_who: dict = Depends(user)) -> list[dict[str, Any]]:
        out = []
        for folder in sorted((root / "datasets").iterdir()):
            if not folder.is_dir():
                continue
            versions = []
            for version in dataset_versions(folder.name):
                files = [p for p in (folder / version).rglob("*") if p.is_file()]
                versions.append({
                    "version": version,
                    "files": len(files),
                    "size_mb": round(sum(p.stat().st_size for p in files) / 1e6, 1),
                })
            out.append({"name": folder.name, "versions": versions})
        return out

    @app.post("/v1/jobs", status_code=201)
    async def submit(spec: str = Form(...), bundle: UploadFile = File(...),
                     who: dict = Depends(user)) -> dict[str, Any]:
        try:
            raw = json.loads(spec)
        except json.JSONDecodeError:
            raise HTTPException(422, "spec must be JSON.")
        if not isinstance(raw, dict):
            raise HTTPException(422, "spec must be a JSON object.")
        entry = str(raw.get("entry") or "").strip()
        if not entry or entry.startswith("/") or ".." in Path(entry).parts:
            raise HTTPException(422, "entry must be a relative path inside your code folder, e.g. train.py.")
        env = raw.get("env") or {}
        if not isinstance(env, dict):
            raise HTTPException(422, "env must be an object.")
        for key in env:
            if not ENV_KEY_RE.match(str(key)) or str(key).startswith(RESERVED_ENV):
                raise HTTPException(422, f"env key {key!r} is not allowed.")
        try:
            gpus = int(raw.get("gpus", 1))
            max_hours = float(raw.get("max_hours", 6))
        except (TypeError, ValueError):
            raise HTTPException(422, "gpus must be an integer and max_hours a number.")
        if gpus not in (0, 1):
            raise HTTPException(422, "This server has one GPU: use gpus=1 or gpus=0.")
        if not 0 < max_hours <= max_hours_limit:
            raise HTTPException(422, f"max_hours must be between 0 and {max_hours_limit:g}.")
        clean: dict[str, Any] = {
            "name": str(raw.get("name") or "")[:120] or None,
            "entry": entry,
            "args": normalise_args(raw.get("args")),
            "env": {str(k): str(v) for k, v in env.items()},
            "gpus": gpus,
            "max_hours": max_hours,
            "base_model": str(raw.get("base_model") or "")[:200] or None,
            "image": str(raw.get("image") or "")[:200] or None,
            "dataset": resolve_dataset(str(raw["dataset"])) if raw.get("dataset") else None,
        }
        if clean["image"] and not who["admin"]:
            raise HTTPException(403, "Only an admin can pick a custom image. Leave image empty.")

        job_id = st.new_job_id()
        jdir = root / "jobs" / job_id
        jdir.mkdir(parents=True)
        try:
            archive = jdir / "bundle.tar.gz"
            await _save_upload(bundle, archive, max_bundle)
            try:
                safe_extract(archive, jdir / "code", max_bundle * 5)
            except (tarfile.TarError, ValueError) as exc:
                raise HTTPException(422, f"Could not unpack the code bundle: {exc}")
            if not (jdir / "code" / entry).is_file():
                raise HTTPException(422, f"{entry} is not in the uploaded folder.")
        except BaseException:
            shutil.rmtree(jdir, ignore_errors=True)
            raise
        store.create_job(job_id, who["name"], clean)
        job = job_or_404(job_id)
        job["queue_position"] = store.queue_position(job_id)
        return job

    @app.get("/v1/jobs")
    def jobs(limit: int = 50, mine: bool = False, who: dict = Depends(user)) -> list[dict[str, Any]]:
        return store.list_jobs(owner=who["name"] if mine else None, limit=limit)

    @app.get("/v1/jobs/{job_id}")
    def job(job_id: str, _who: dict = Depends(user)) -> dict[str, Any]:
        found = job_or_404(job_id)
        found["queue_position"] = store.queue_position(job_id)
        return found

    @app.post("/v1/jobs/{job_id}/cancel")
    def cancel(job_id: str, who: dict = Depends(user)) -> dict[str, Any]:
        found = job_or_404(job_id)
        if found["owner"] != who["name"] and not who["admin"]:
            raise HTTPException(403, "Only the job's owner or an admin can cancel it.")
        if found["status"] in st.FINISHED:
            raise HTTPException(409, f"Job already {found['status']}.")
        store.request_cancel(job_id)
        return job_or_404(job_id)

    @app.get("/v1/jobs/{job_id}/logs")
    def logs(job_id: str, offset: int = 0, _who: dict = Depends(user)) -> dict[str, Any]:
        found = job_or_404(job_id)
        path = root / "jobs" / job_id / "job.log"
        text, next_offset = "", max(offset, 0)
        if path.is_file():
            with open(path, "rb") as fh:
                fh.seek(next_offset)
                data = fh.read(256 * 1024)
            text = data.decode(errors="replace")
            next_offset += len(data)
        done = found["status"] in st.FINISHED and (not path.is_file() or next_offset >= path.stat().st_size)
        return {"text": text, "offset": next_offset, "status": found["status"], "done": done}

    @app.get("/v1/jobs/{job_id}/metrics")
    def metrics(job_id: str, _who: dict = Depends(user)) -> list[dict[str, Any]]:
        job_or_404(job_id)
        path = root / "jobs" / job_id / "outputs" / "metrics.jsonl"
        rows: list[dict[str, Any]] = []
        if path.is_file():
            for line in path.read_text(errors="replace").splitlines():
                try:
                    item = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(item, dict):
                    rows.append(item)
        return rows[-5000:]

    def outputs_dir(job_id: str) -> Path:
        job_or_404(job_id)
        return (root / "jobs" / job_id / "outputs").resolve()

    @app.get("/v1/jobs/{job_id}/outputs")
    def outputs(job_id: str, _who: dict = Depends(user)) -> list[dict[str, Any]]:
        base = outputs_dir(job_id)
        if not base.is_dir():
            return []
        return [
            {"path": str(p.relative_to(base)), "size_bytes": p.stat().st_size}
            for p in sorted(base.rglob("*")) if p.is_file()
        ]

    @app.get("/v1/jobs/{job_id}/outputs/file")
    def output_file(job_id: str, path: str, _who: dict = Depends(user)):
        base = outputs_dir(job_id)
        target = (base / path).resolve()
        if not target.is_relative_to(base) or not target.is_file():
            raise HTTPException(404, "No such output file.")
        return FileResponse(target, filename=target.name)

    @app.get("/v1/jobs/{job_id}/outputs/archive")
    def output_archive(job_id: str, _who: dict = Depends(user)):
        base = outputs_dir(job_id)
        handle = tempfile.NamedTemporaryFile(suffix=".tar.gz", delete=False)
        handle.close()
        with tarfile.open(handle.name, "w:gz") as tf:
            if base.is_dir():
                tf.add(base, arcname=".")
        return FileResponse(handle.name, filename=f"{job_id}-outputs.tar.gz",
                            background=BackgroundTask(os.unlink, handle.name))

    @app.get("/v1/jobs/{job_id}/bundle")
    def job_bundle(job_id: str, _who: dict = Depends(user)):
        job_or_404(job_id)
        path = root / "jobs" / job_id / "bundle.tar.gz"
        if not path.is_file():
            raise HTTPException(404, "The code bundle is gone.")
        return FileResponse(path, filename=f"{job_id}-code.tar.gz")

    # ---- admin --------------------------------------------------------------
    @app.post("/v1/datasets/{name}/{version}", status_code=201)
    async def upload_dataset(name: str, version: str, archive: UploadFile = File(...),
                             _who: dict = Depends(admin)) -> dict[str, Any]:
        if not NAME_RE.match(name) or not NAME_RE.match(version):
            raise HTTPException(422, "Use lowercase letters, digits, '.', '_' or '-' for name and version.")
        dest = root / "datasets" / name / version
        if dest.exists():
            raise HTTPException(409, f"{name}:{version} already exists. Upload a new version instead.")
        with tempfile.TemporaryDirectory(dir=root) as tmp:
            tmp_archive = Path(tmp) / "upload.tar.gz"
            await _save_upload(archive, tmp_archive, max_dataset)
            staging = Path(tmp) / "data"
            try:
                safe_extract(tmp_archive, staging, max_dataset * 3)
            except (tarfile.TarError, ValueError) as exc:
                raise HTTPException(422, f"Could not unpack the dataset: {exc}")
            dest.parent.mkdir(parents=True, exist_ok=True)
            staging.rename(dest)
        return {"name": name, "version": version}

    return app
