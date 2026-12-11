# VIScan training platform

Trainers send code from their own PC. It runs on the GPU server in a container, and they follow the run, see
the loss chart and download the results. They only need a token and https://ai.viscan.site. They do not need
SSH, Docker, Tailscale or access to the server.

```
 Trainer's PC          Cloudflare        GPU server "viscan" (no open ports)
 ┌──────────────────────┐ HTTPS  ┌───────────────────────────────────────────────┐
 │ viscan-train SDK/CLI │ ─────► │ viscan-train API :8700 (token, queue, logs)   │
 │ or browser dashboard │ ◄───── │   └─ runner: one job at a time, each in its   │
 └──────────────────────┘        │      own container from viscan-train-base     │
                                 │      /workspace code  /data dataset (ro)      │
                                 │      /outputs results /cache HF + pip         │
                                 └───────────────────────────────────────────────┘
```

## For the trainer

1. Get a token from the admin.
2. Install the SDK from the server and log in:

   ```bash
   pip install https://ai.viscan.site/sdk/viscan_train-0.1.0-py3-none-any.whl
   viscan-train login --url https://ai.viscan.site --token <your token>
   ```

3. Write `train.py` the usual way, with three conventions:
   - read the dataset from `data_dir()`, which is `/data` on the server
   - write the model and results to `output_dir()`, which is `/outputs`
   - optionally call `log(step=..., loss=...)` to see charts on the dashboard

   ```python
   from viscan_train import data_dir, output_dir, log
   ```

   Put extra packages in `requirements.txt` next to `train.py`. They are installed before the run. PyTorch,
   transformers, peft, accelerate, bitsandbytes and datasets are already in the image.

4. Run it from your code folder:

   ```bash
   viscan-train datasets                                  # what you can train on
   viscan-train run train.py --dataset malhari -- --steps 200 --lr 1e-4
   viscan-train jobs
   viscan-train logs <job> -f
   viscan-train download <job>                            # → runs/<job>/
   viscan-train cancel <job>
   ```

   Or from Python or a notebook:

   ```python
   from viscan_train import Client
   job = Client().run("train.py", dataset="malhari", args={"steps": 200})
   job.stream_logs()
   job.download()
   ```

   The dashboard at https://ai.viscan.site shows every job, its live log, loss charts and outputs.

What gets uploaded: the code folder, except `.git`, virtualenvs, `data/`, `outputs/`, `runs/` and weight
files (`*.safetensors`, `*.bin`, `*.pt`, `*.ckpt`). Add more patterns to `.viscanignore`. The limit is 200 MB.
Datasets live on the server; do not upload them with your code.

Try it with `examples/hello-gpu`:

```bash
cd examples/hello-gpu && viscan-train run train.py -- --steps 300
```

## For the admin

The platform runs on the server from `~/viscan-train/src`, with data in `~/viscan-train/data`.

```bash
# deploy or update, from the repo on your PC
rsync -az --delete --exclude .env training-platform/ gashcode@viscan:viscan-train/src/
ssh gashcode@viscan 'cd ~/viscan-train/src && docker compose up -d --build api'
# rebuild the job image after changing images/base/Dockerfile or the SDK
ssh gashcode@viscan 'cd ~/viscan-train/src && docker compose --profile build build base'

# tokens (shown once)
ssh gashcode@viscan docker exec viscan-train python -m viscan_train_server.admin create-token <name>
ssh gashcode@viscan docker exec viscan-train python -m viscan_train_server.admin list-tokens
ssh gashcode@viscan docker exec viscan-train python -m viscan_train_server.admin revoke-token <name>

# datasets: from your PC with an admin token, or copy into data/datasets/<name>/<version>/ on the server
viscan-train dataset-upload malhari v1 ./data/malhari
```

Settings are in `~/viscan-train/src/.env` (see `.env.example`). The public address is a Cloudflare Tunnel:
the `tunnel` service connects out to Cloudflare with `CLOUDFLARE_TUNNEL_TOKEN`, and Cloudflare sends
`ai.viscan.site` to `http://api:8700`. No port is open to the internet. `VT_BIND` is the server's Tailscale IP,
so admins can also reach the API at http://viscan:8700 from the tailnet. A `@reboot` crontab entry starts
everything again after a reboot.

Cloudflare caps a request body at 100 MB and a response that takes more than 100 s to start. Code bundles are
far below that. Upload datasets over Tailscale instead: `viscan-train login --url http://viscan:8700 ...`.

### Limits and safety

- One job at a time, because there is one GPU. Others wait in the queue.
- Each job gets at most `VT_JOB_MEM_LIMIT` of RAM and `max_hours` of time (6 h by default, up to `VT_MAX_HOURS`).
- Job containers do not get the Docker socket and run with `no-new-privileges`. Datasets are mounted
  read-only. They do have internet access, to download base models and pip packages.
- Only admin tokens can upload datasets or choose a custom image.
- The site is public, so every `/v1` route needs a token. `/`, `/v1/health` and `/sdk` are open: they show
  no data. Tokens are 32 random bytes and can be revoked at once. Cloudflare Access can add a login in front
  of the site later.
- Every job keeps its uploaded code (`GET /v1/jobs/<id>/bundle`), so any model can be traced to the code that
  produced it.

## API

All `/v1` routes except `/v1/health` need `Authorization: Bearer <token>`.

| Method | Path | Purpose |
|---|---|---|
| GET | `/v1/health` | runner state and job counts |
| GET | `/v1/me` | who the token belongs to |
| GET | `/v1/datasets` | datasets and versions |
| POST | `/v1/datasets/{name}/{version}` | admin: upload a `.tar.gz` dataset |
| POST | `/v1/jobs` | multipart: `spec` (JSON) and `bundle` (`.tar.gz` of the code) |
| GET | `/v1/jobs`, `/v1/jobs/{id}` | list jobs, one job |
| POST | `/v1/jobs/{id}/cancel` | stop a queued or running job |
| GET | `/v1/jobs/{id}/logs?offset=N` | log text from a byte offset |
| GET | `/v1/jobs/{id}/metrics` | rows written by `log()` |
| GET | `/v1/jobs/{id}/outputs`, `/outputs/file?path=`, `/outputs/archive` | results |
| GET | `/v1/jobs/{id}/bundle` | the exact code that ran |

The job `spec` contains `entry`, `args` (a list or `{"name": value}`), `dataset` (`name` or `name:version`),
`base_model` (passed as `VISCAN_BASE_MODEL`), `gpus` (0 or 1), `max_hours`, `env` and `name`.

## Tests

```bash
cd training-platform/server
pip install -r requirements.txt httpx pytest requests
python -m pytest tests
```
