"""API tests with the runner switched off: no Docker or GPU needed."""

import io
import json
import tarfile
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from viscan_train_server import store as st
from viscan_train_server.main import create_app
from viscan_train_server.runner import build_script


def _bundle(files: dict[str, str]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for name, text in files.items():
            data = text.encode()
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    return buf.getvalue()


@pytest.fixture
def env(tmp_path):
    app = create_app(root=tmp_path, start_runner=False)
    store = app.state.store
    trainer = store.create_token("trainer")
    boss = store.create_token("boss", admin=True)
    with TestClient(app) as client:
        yield client, tmp_path, store, {"Authorization": f"Bearer {trainer}"}, {"Authorization": f"Bearer {boss}"}


def _submit(client, headers, spec, files=None):
    return client.post(
        "/v1/jobs", headers=headers,
        data={"spec": json.dumps(spec)},
        files={"bundle": ("code.tar.gz", _bundle(files or {"train.py": "print(1)"}), "application/gzip")},
    )


def test_requests_without_a_token_are_refused(env):
    client, *_ = env
    assert client.get("/v1/jobs").status_code == 401
    assert client.get("/v1/jobs", headers={"Authorization": "Bearer vt_nope"}).status_code == 401
    assert client.get("/v1/health").status_code == 200


def test_revoked_token_stops_working(env):
    client, _root, store, trainer, _ = env
    assert client.get("/v1/me", headers=trainer).json() == {"name": "trainer", "admin": False}
    store.revoke_token("trainer")
    assert client.get("/v1/me", headers=trainer).status_code == 401


def test_submit_queues_a_job_with_its_code(env):
    client, root, _store, trainer, _ = env
    r = _submit(client, trainer, {"entry": "train.py", "args": {"steps": 5, "fast": True, "skip": False}})
    assert r.status_code == 201, r.text
    job = r.json()
    assert job["status"] == "queued" and job["owner"] == "trainer" and job["queue_position"] == 1
    assert job["spec"]["args"] == ["--steps", "5", "--fast"]
    assert (root / "jobs" / job["id"] / "code" / "train.py").read_text() == "print(1)"


@pytest.mark.parametrize("spec,needle", [
    ({"entry": "../etc/passwd"}, "relative path"),
    ({"entry": "/train.py"}, "relative path"),
    ({"entry": "missing.py"}, "not in the uploaded folder"),
    ({"entry": "train.py", "gpus": 2}, "one GPU"),
    ({"entry": "train.py", "env": {"VISCAN_OUTPUT_DIR": "/"}}, "not allowed"),
    ({"entry": "train.py", "dataset": "nothing"}, "No dataset"),
    ({"entry": "train.py", "image": "evil:latest"}, "admin"),
])
def test_bad_specs_are_refused(env, spec, needle):
    client, root, _store, trainer, _ = env
    r = _submit(client, trainer, spec)
    assert r.status_code in (403, 422) and needle in r.text
    assert not any((root / "jobs").iterdir())


def test_bundle_cannot_escape_its_folder(env):
    client, root, _store, trainer, _ = env
    r = _submit(client, trainer, {"entry": "train.py"}, {"train.py": "x", "../../escape.txt": "x"})
    assert r.status_code == 422
    assert not (root.parent / "escape.txt").exists()


def test_dataset_upload_is_admin_only_and_resolves_latest(env):
    client, _root, _store, trainer, boss = env
    files = {"archive": ("d.tar.gz", _bundle({"manifest.csv": "a,b\n"}), "application/gzip")}
    assert client.post("/v1/datasets/malhari/v1", headers=trainer, files=files).status_code == 403
    for version in ("v1", "v2"):
        files = {"archive": ("d.tar.gz", _bundle({"manifest.csv": "a,b\n"}), "application/gzip")}
        assert client.post(f"/v1/datasets/malhari/{version}", headers=boss, files=files).status_code == 201
    listed = client.get("/v1/datasets", headers=trainer).json()
    assert [v["version"] for v in listed[0]["versions"]] == ["v1", "v2"]
    job = _submit(client, trainer, {"entry": "train.py", "dataset": "malhari"}).json()
    assert job["spec"]["dataset"] == {"name": "malhari", "version": "v2"}


def test_queue_runs_one_job_at_a_time_and_cancel(env):
    client, _root, store, trainer, boss = env
    first = _submit(client, trainer, {"entry": "train.py"}).json()["id"]
    time.sleep(0.01)
    second = _submit(client, trainer, {"entry": "train.py"}).json()["id"]
    assert store.claim_next()["id"] == first
    assert store.claim_next() is None
    assert client.post(f"/v1/jobs/{second}/cancel", headers=trainer).json()["status"] == "cancelled"
    store.mark_running(first)
    assert client.post(f"/v1/jobs/{first}/cancel", headers=boss).json()["cancel_requested"] is True


def test_logs_metrics_and_outputs(env):
    client, root, store, trainer, _ = env
    job_id = _submit(client, trainer, {"entry": "train.py"}).json()["id"]
    jdir = root / "jobs" / job_id
    (jdir / "job.log").write_text("hello\nworld\n")
    (jdir / "outputs").mkdir()
    (jdir / "outputs" / "metrics.jsonl").write_text('{"step": 1, "loss": 0.5}\nnot json\n')
    (jdir / "outputs" / "model.pt").write_bytes(b"w")
    first = client.get(f"/v1/jobs/{job_id}/logs", headers=trainer).json()
    assert first["text"] == "hello\nworld\n" and first["done"] is False
    store.finish(job_id, st.SUCCEEDED, exit_code=0)
    again = client.get(f"/v1/jobs/{job_id}/logs?offset={first['offset']}", headers=trainer).json()
    assert again["text"] == "" and again["done"] is True
    assert client.get(f"/v1/jobs/{job_id}/metrics", headers=trainer).json() == [{"step": 1, "loss": 0.5}]
    paths = {f["path"] for f in client.get(f"/v1/jobs/{job_id}/outputs", headers=trainer).json()}
    assert paths == {"metrics.jsonl", "model.pt"}
    assert client.get(f"/v1/jobs/{job_id}/outputs/file?path=model.pt", headers=trainer).content == b"w"
    assert client.get(f"/v1/jobs/{job_id}/outputs/file?path=../job.log", headers=trainer).status_code == 404
    archive = client.get(f"/v1/jobs/{job_id}/outputs/archive", headers=trainer)
    with tarfile.open(fileobj=io.BytesIO(archive.content)) as tf:
        assert "./model.pt" in tf.getnames()


def test_script_quotes_arguments():
    script = build_script({"entry": "train.py", "args": ["--name", "a b; rm -rf /"]})
    assert "exec python -u train.py --name 'a b; rm -rf /'" in script


def test_restart_marks_running_jobs_failed(tmp_path):
    store = st.Store(tmp_path / "state.db")
    store.create_job("j1", "t", {"entry": "train.py"})
    store.claim_next()
    store.mark_running("j1")
    assert store.fail_unfinished("restarted") == ["j1"]
    assert store.get_job("j1")["status"] == "failed"
