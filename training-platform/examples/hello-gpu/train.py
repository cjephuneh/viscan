"""Smallest real job: checks the GPU, trains a tiny model, logs the loss, saves it.

  viscan-train run train.py -- --steps 300
"""

import argparse
import json
import os

import torch

from viscan_train import data_dir, log, output_dir

parser = argparse.ArgumentParser()
parser.add_argument("--steps", type=int, default=300)
parser.add_argument("--lr", type=float, default=0.05)
args = parser.parse_args()

device = "cuda" if torch.cuda.is_available() else "cpu"
print(f"torch {torch.__version__}, device {device}")
if device == "cuda":
    props = torch.cuda.get_device_properties(0)
    print(f"GPU: {props.name}, {props.total_memory / 2**30:.1f} GiB")

data = data_dir()
if data.is_dir():
    files = [p for p in data.rglob("*") if p.is_file()]
    print(f"dataset at {data}: {len(files)} files")
else:
    print("no dataset attached (use --dataset to mount one at /data)")

torch.manual_seed(0)
x = torch.randn(4096, 16, device=device)
true_w = torch.randn(16, 1, device=device)
y = x @ true_w + 0.01 * torch.randn(4096, 1, device=device)
model = torch.nn.Linear(16, 1).to(device)
optim = torch.optim.SGD(model.parameters(), lr=args.lr)

for step in range(1, args.steps + 1):
    loss = torch.nn.functional.mse_loss(model(x), y)
    optim.zero_grad()
    loss.backward()
    optim.step()
    if step % 10 == 0 or step == 1:
        log(step=step, loss=loss)
    if step % 50 == 0:
        print(f"step {step}/{args.steps}  loss {loss.item():.5f}")

out = output_dir()
torch.save(model.state_dict(), out / "model.pt")
(out / "summary.json").write_text(json.dumps({
    "final_loss": loss.item(), "steps": args.steps, "device": device, "job": os.environ.get("VISCAN_JOB_ID"),
}, indent=2))
print(f"saved model and summary to {out}")
