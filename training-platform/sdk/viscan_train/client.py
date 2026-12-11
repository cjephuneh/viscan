"""HTTP client for the VIScan training API."""

from __future__ import annotations

import fnmatch
import json
import os
import sys
import tarfile
import tempfile
import time
from pathlib import Path
from typing import Any, Iterable, TextIO

import requests

CONFIG = Path(os.environ.get("VISCAN_TRAIN_CONFIG", Path.home() / ".config" / "viscan-train" / "config.json"))
DEFAULT_IGNORE = [
    ".git", ".hg", ".venv", "venv", "__pycache__", "*.pyc", ".ipynb_checkpoints",
    ".mypy_cache", ".pytest_cache", "node_modules", ".DS_Store", "outputs", "runs", "wandb",
    "data", "*.safetensors", "*.bin", "*.pt", "*.ckpt", ".env",
]
FINISHED = {"succeeded", "failed", "cancelled", "timed_out"}


class ViscanTrainError(RuntimeError):
    pass


def load_config() -> dict[str, str]:
    try:
        return json.loads(CONFIG.read_text())
    except (OSError, ValueError):
        return {}


def save_config(url: str, token: str) -> Path:
    CONFIG.parent.mkdir(parents=True, exist_ok=True)
    CONFIG.write_text(json.dumps({"url": url, "token": token}, indent=2))
    try:
        CONFIG.chmod(0o600)
    except OSError:
        pass
    return CONFIG


def _ignore_patterns(folder: Path) -> list[str]:
    patterns = list(DEFAULT_IGNORE)
    extra = folder / ".viscanignore"
    if extra.is_file():
        for line in extra.read_text().splitlines():
            line = line.strip()
            if line.startswith("!"):
                patterns = [p for p in patterns if p != line[1:]]
            elif line and not line.startswith("#"):
                patterns.append(line.rstrip("/"))
    return patterns


def _ignored(rel: Path, patterns: Iterable[str]) -> bool:
    text = rel.as_posix()
    return any(
        fnmatch.fnmatch(text, p) or any(fnmatch.fnmatch(part, p) for part in rel.parts)
        for p in patterns
    )


def pack(folder: str | Path, max_mb: int = 200) -> tuple[Path, list[str]]:
    """Tar the code folder, skipping data, weights, venvs and .viscanignore entries."""
    folder = Path(folder).resolve()
    if not folder.is_dir():
        raise ViscanTrainError(f"{folder} is not a folder.")
    patterns = _ignore_patterns(folder)
    files: list[str] = []
    total = 0
    handle = tempfile.NamedTemporaryFile(suffix=".tar.gz", delete=False)
    handle.close()
    with tarfile.open(handle.name, "w:gz") as tf:
        for path in sorted(folder.rglob("*")):
            rel = path.relative_to(folder)
            if not path.is_file() or path.is_symlink() or _ignored(rel, patterns):
                continue
            total += path.stat().st_size
            if total > max_mb * 1024 * 1024:
                os.unlink(handle.name)
                raise ViscanTrainError(
                    f"The code folder is over {max_mb} MB. Put data and weights in .viscanignore; "
                    "datasets live on the server."
                )
            tf.add(path, arcname=rel.as_posix())
            files.append(rel.as_posix())
    return Path(handle.name), files


class Client:
    def __init__(self, url: str | None = None, token: str | None = None, timeout: float = 60):
        cfg = load_config()
        self.url = (url or os.environ.get("VISCAN_TRAIN_URL") or cfg.get("url") or "").rstrip("/")
        token = token or os.environ.get("VISCAN_TOKEN") or cfg.get("token")
        if not self.url or not token:
            raise ViscanTrainError(
                "No server or token. Run `viscan-train login --url <server> --token <token>`, "
                "or set VISCAN_TRAIN_URL and VISCAN_TOKEN."
            )
        self.timeout = timeout
        self.session = requests.Session()
        self.session.headers["Authorization"] = f"Bearer {token}"

    def _request(self, method: str, path: str, **kwargs: Any) -> requests.Response:
        kwargs.setdefault("timeout", self.timeout)
        try:
            response = self.session.request(method, self.url + path, **kwargs)
        except requests.ConnectionError as exc:
            raise ViscanTrainError(
                f"Cannot reach {self.url}. Check the address and your internet connection."
            ) from exc
        if response.status_code >= 400:
            try:
                detail = response.json().get("detail")
            except ValueError:
                detail = response.text[:300]
            raise ViscanTrainError(f"{response.status_code}: {detail}")
        return response

    def _json(self, method: str, path: str, **kwargs: Any) -> Any:
        return self._request(method, path, **kwargs).json()

    # ---- reading --------------------------------------------------------------
    def me(self) -> dict[str, Any]:
        return self._json("GET", "/v1/me")

    def health(self) -> dict[str, Any]:
        return self._json("GET", "/v1/health")

    def datasets(self) -> list[dict[str, Any]]:
        return self._json("GET", "/v1/datasets")

    def jobs(self, limit: int = 20, mine: bool = False) -> list[dict[str, Any]]:
        return self._json("GET", "/v1/jobs", params={"limit": limit, "mine": mine})

    def job(self, job_id: str) -> "Job":
        return Job(self, self._json("GET", f"/v1/jobs/{job_id}"))

    # ---- running --------------------------------------------------------------
    def run(self, entry: str = "train.py", code_dir: str | Path = ".", *,
            args: dict[str, Any] | list[str] | None = None, dataset: str | None = None,
            base_model: str | None = None, gpus: int = 1, max_hours: float = 6,
            env: dict[str, str] | None = None, name: str | None = None,
            image: str | None = None) -> "Job":
        """Upload code_dir and queue `entry` on the GPU server. Returns at once."""
        if not (Path(code_dir) / entry).is_file():
            raise ViscanTrainError(f"{entry} is not in {Path(code_dir).resolve()}.")
        spec = {"entry": entry, "args": args, "dataset": dataset, "base_model": base_model,
                "gpus": gpus, "max_hours": max_hours, "env": env or {}, "name": name, "image": image}
        archive, _files = pack(code_dir)
        try:
            with open(archive, "rb") as fh:
                data = self._json("POST", "/v1/jobs", data={"spec": json.dumps(spec)},
                                  files={"bundle": ("code.tar.gz", fh, "application/gzip")},
                                  timeout=max(self.timeout, 600))
        finally:
            os.unlink(archive)
        return Job(self, data)

    def upload_dataset(self, name: str, version: str, folder: str | Path) -> dict[str, Any]:
        """Admin only: send a local folder as dataset name:version."""
        folder = Path(folder).resolve()
        handle = tempfile.NamedTemporaryFile(suffix=".tar.gz", delete=False)
        handle.close()
        try:
            with tarfile.open(handle.name, "w:gz") as tf:
                tf.add(folder, arcname=".")
            with open(handle.name, "rb") as fh:
                return self._json("POST", f"/v1/datasets/{name}/{version}",
                                  files={"archive": ("data.tar.gz", fh, "application/gzip")},
                                  timeout=None)
        finally:
            os.unlink(handle.name)


class Job:
    def __init__(self, client: Client, data: dict[str, Any]):
        self.client = client
        self.data = data
        self.id: str = data["id"]

    def __repr__(self) -> str:
        return f"<Job {self.id} {self.status}>"

    @property
    def status(self) -> str:
        return self.data["status"]

    @property
    def done(self) -> bool:
        return self.status in FINISHED

    def refresh(self) -> "Job":
        self.data = self.client._json("GET", f"/v1/jobs/{self.id}")
        return self

    def cancel(self) -> "Job":
        self.data = self.client._json("POST", f"/v1/jobs/{self.id}/cancel")
        return self

    def logs(self) -> str:
        chunks, offset = [], 0
        while True:
            part = self.client._json("GET", f"/v1/jobs/{self.id}/logs", params={"offset": offset})
            chunks.append(part["text"])
            if part["offset"] == offset:
                return "".join(chunks)
            offset = part["offset"]

    def stream_logs(self, out: TextIO = sys.stdout, poll: float = 2.0) -> "Job":
        """Print the log as it grows, until the job finishes."""
        offset = 0
        while True:
            part = self.client._json("GET", f"/v1/jobs/{self.id}/logs", params={"offset": offset})
            if part["text"]:
                out.write(part["text"])
                out.flush()
            offset = part["offset"]
            if part["done"]:
                break
            if not part["text"]:
                time.sleep(poll)
        return self.refresh()

    def wait(self, poll: float = 5.0) -> "Job":
        while not self.refresh().done:
            time.sleep(poll)
        return self

    def metrics(self) -> list[dict[str, Any]]:
        return self.client._json("GET", f"/v1/jobs/{self.id}/metrics")

    def outputs(self) -> list[dict[str, Any]]:
        return self.client._json("GET", f"/v1/jobs/{self.id}/outputs")

    def download(self, to: str | Path | None = None) -> Path:
        """Fetch everything the job wrote to /outputs into runs/<job id>/."""
        dest = Path(to or Path("runs") / self.id)
        dest.mkdir(parents=True, exist_ok=True)
        response = self.client._request("GET", f"/v1/jobs/{self.id}/outputs/archive", stream=True, timeout=None)
        handle = tempfile.NamedTemporaryFile(suffix=".tar.gz", delete=False)
        try:
            for chunk in response.iter_content(1024 * 1024):
                handle.write(chunk)
            handle.close()
            with tarfile.open(handle.name, "r:gz") as tf:
                try:
                    tf.extractall(dest, filter="data")
                except TypeError:  # Python < 3.12
                    tf.extractall(dest)
        finally:
            os.unlink(handle.name)
        return dest
