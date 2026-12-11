import tarfile

from viscan_train.client import pack
from viscan_train import track


def test_pack_skips_data_weights_and_ignored(tmp_path):
    (tmp_path / "train.py").write_text("x")
    (tmp_path / "lib").mkdir()
    (tmp_path / "lib" / "util.py").write_text("x")
    for skipped in (".git/config", "data/img.jpg", "weights/model.safetensors", "notes/secret.txt", "__pycache__/a.pyc"):
        path = tmp_path / skipped
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("x")
    (tmp_path / ".viscanignore").write_text("notes/\n")
    archive, files = pack(tmp_path)
    assert sorted(files) == [".viscanignore", "lib/util.py", "train.py"]
    with tarfile.open(archive) as tf:
        assert sorted(tf.getnames()) == sorted(files)


def test_log_writes_jsonl(tmp_path, monkeypatch):
    monkeypatch.setenv("VISCAN_OUTPUT_DIR", str(tmp_path))
    track.log(step=3, loss=0.25, bad=float("nan"))
    line = (tmp_path / "metrics.jsonl").read_text()
    assert '"step": 3' in line and '"loss": 0.25' in line and '"bad": null' in line


def test_cli_passes_only_args_after_double_dash(tmp_path, monkeypatch):
    from viscan_train import cli

    (tmp_path / "train.py").write_text("x")
    seen = {}

    class FakeJob:
        id, data, status = "j1", {"queue_position": 1}, "queued"

    class FakeClient:
        def run(self, entry, code_dir, **kwargs):
            seen.update(entry=entry, **kwargs)
            return FakeJob()

    monkeypatch.setattr(cli, "Client", FakeClient)
    cli.main(["run", "train.py", "--dir", str(tmp_path), "--name", "hello gpu", "-d", "--", "--steps", "300"])
    assert seen["entry"] == "train.py" and seen["name"] == "hello gpu"
    assert seen["args"] == ["--steps", "300"]
