"""viscan-train: run training code on the VIScan GPU server.

  viscan-train login --url http://viscan:8700 --token <token>
  viscan-train datasets
  viscan-train run train.py --dataset malhari -- --steps 200 --lr 1e-4
  viscan-train jobs
  viscan-train logs <job> --follow
  viscan-train download <job>
  viscan-train cancel <job>
"""

from __future__ import annotations

import argparse
import json
import sys
import time

from .client import CONFIG, Client, ViscanTrainError, save_config


def _ago(ts: float | None) -> str:
    if not ts:
        return "-"
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts))


def _dur(seconds: float | None) -> str:
    if seconds is None:
        return "-"
    m, s = divmod(int(seconds), 60)
    h, m = divmod(m, 60)
    return f"{h}h{m:02d}m" if h else f"{m}m{s:02d}s"


def _print_jobs(jobs: list[dict]) -> None:
    if not jobs:
        print("No jobs yet. Start one with: viscan-train run train.py")
        return
    print(f"{'JOB':<22} {'STATUS':<10} {'OWNER':<12} {'ENTRY':<20} {'DATASET':<16} {'CREATED':<17} TIME")
    for j in jobs:
        ds = j["spec"].get("dataset") or {}
        dataset = f"{ds['name']}:{ds['version']}" if ds else "-"
        print(f"{j['id']:<22} {j['status']:<10} {j['owner'][:12]:<12} {j['spec']['entry'][:20]:<20} "
              f"{dataset[:16]:<16} {_ago(j['created_at']):<17} {_dur(j['duration_seconds'])}")


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="viscan-train", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("login", help="save the server address and your token")
    p.add_argument("--url", required=True)
    p.add_argument("--token", required=True)

    sub.add_parser("whoami", help="check the saved token")
    sub.add_parser("status", help="server health and queue")
    sub.add_parser("datasets", help="datasets you can train on")

    p = sub.add_parser("run", help="upload a folder and start a job",
                       description="Everything after -- is passed to your script.")
    p.add_argument("entry", nargs="?", default="train.py")
    p.add_argument("--dir", default=".", help="code folder to upload (default: here)")
    p.add_argument("--dataset", help="name or name:version, mounted at /data")
    p.add_argument("--base-model", help="passed to your code as VISCAN_BASE_MODEL")
    p.add_argument("--gpus", type=int, default=1)
    p.add_argument("--max-hours", type=float, default=6)
    p.add_argument("--env", action="append", default=[], metavar="KEY=VALUE")
    p.add_argument("--name", help="a label for this run")
    p.add_argument("--detach", "-d", action="store_true", help="return at once instead of following the log")

    p = sub.add_parser("jobs", help="recent jobs")
    p.add_argument("--mine", action="store_true")
    p.add_argument("--limit", type=int, default=20)

    p = sub.add_parser("show", help="one job's details")
    p.add_argument("job")
    p = sub.add_parser("logs", help="print a job's log")
    p.add_argument("job")
    p.add_argument("--follow", "-f", action="store_true")
    p = sub.add_parser("metrics", help="numbers the job logged")
    p.add_argument("job")
    p = sub.add_parser("cancel", help="stop a job")
    p.add_argument("job")
    p = sub.add_parser("download", help="fetch a job's outputs")
    p.add_argument("job")
    p.add_argument("--to")

    p = sub.add_parser("dataset-upload", help="admin: upload a folder as a dataset")
    p.add_argument("name")
    p.add_argument("version")
    p.add_argument("folder")

    argv = list(sys.argv[1:] if argv is None else argv)
    script_args: list[str] = []
    if "--" in argv:
        cut = argv.index("--")
        argv, script_args = argv[:cut], argv[cut + 1:]
    args = parser.parse_args(argv)
    try:
        if args.command == "login":
            client = Client(url=args.url, token=args.token)
            who = client.me()
            path = save_config(client.url, args.token)
            print(f"Logged in as {who['name']}{' (admin)' if who['admin'] else ''}. Saved to {path}")
            return
        client = Client()
        if args.command == "whoami":
            who = client.me()
            print(f"{who['name']}{' (admin)' if who['admin'] else ''} on {client.url} (config: {CONFIG})")
        elif args.command == "status":
            print(json.dumps(client.health(), indent=2))
        elif args.command == "datasets":
            for ds in client.datasets():
                for v in ds["versions"]:
                    print(f"{ds['name']}:{v['version']:<12} {v['files']:>7} files {v['size_mb']:>10} MB")
        elif args.command == "run":
            env = {}
            for item in args.env:
                key, sep, value = item.partition("=")
                if not sep:
                    parser.error(f"--env needs KEY=VALUE, got {item!r}")
                env[key] = value
            job = client.run(args.entry, args.dir, args=script_args, dataset=args.dataset,
                             base_model=args.base_model, gpus=args.gpus, max_hours=args.max_hours,
                             env=env, name=args.name)
            pos = job.data.get("queue_position")
            print(f"Job {job.id} queued" + (f" (position {pos})" if pos and pos > 1 else "") + ".")
            if args.detach:
                print(f"Follow it with: viscan-train logs {job.id} -f")
                return
            try:
                job.stream_logs()
            except KeyboardInterrupt:
                print(f"\nStopped following. The job keeps running: viscan-train logs {job.id} -f")
                return
            print(f"\nJob {job.id} {job.status}. Outputs: viscan-train download {job.id}")
            if job.status != "succeeded":
                sys.exit(1)
        elif args.command == "jobs":
            _print_jobs(client.jobs(limit=args.limit, mine=args.mine))
        elif args.command == "show":
            print(json.dumps(client.job(args.job).data, indent=2))
        elif args.command == "logs":
            job = client.job(args.job)
            if args.follow:
                try:
                    job.stream_logs()
                except KeyboardInterrupt:
                    return
            else:
                sys.stdout.write(job.logs())
        elif args.command == "metrics":
            for row in client.job(args.job).metrics():
                print(json.dumps(row))
        elif args.command == "cancel":
            print(f"{args.job}: {client.job(args.job).cancel().status}")
        elif args.command == "download":
            print(f"Saved to {client.job(args.job).download(args.to)}")
        elif args.command == "dataset-upload":
            print(client.upload_dataset(args.name, args.version, args.folder))
    except ViscanTrainError as exc:
        sys.exit(f"error: {exc}")


if __name__ == "__main__":
    main()
