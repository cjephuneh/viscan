"""Fine-tune a small vision-language model to read a cervix photo as VIA.

The model looks at one image and answers with one word:
  VIA_POSITIVE   acetowhite lesion (Malhari CIN1-3, expert ACETO_POSITIVE)
  VIA_NEGATIVE   no acetowhite lesion (ACETO_NEGATIVE, transformation-zone photos)
  INADEQUATE     not a white-light acetic-acid photo (Lugol iodine, green filter, not a cervix)

Run it from this folder:

  viscan-train run train.py --dataset viscan-via -- --epochs 3
  viscan-train run train.py --dataset viscan-via --base-model HuggingFaceTB/SmolVLM-500M-Instruct

The dataset is a folder with manifest.csv (path, modality, label, patient) and the images.
Patients are split between train and test, so photos of one cervix never sit on both sides.
Results land in /outputs: adapter/ (LoRA weights), eval.json, and optionally merged/.
SmolVLM-256M fits on a 4 GB GPU. Bigger models need a bigger GPU.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import random
import time
from collections import Counter, defaultdict
from pathlib import Path

import torch
from PIL import Image

from viscan_train import data_dir, log, output_dir

CLASSES = ["VIA_POSITIVE", "VIA_NEGATIVE", "INADEQUATE"]
LABEL_TO_CLASS = {
    "CIN1": "VIA_POSITIVE", "CIN2": "VIA_POSITIVE", "CIN3": "VIA_POSITIVE", "ACETO_POSITIVE": "VIA_POSITIVE",
    "ACETO_NEGATIVE": "VIA_NEGATIVE", "TZ1": "VIA_NEGATIVE", "TZ2": "VIA_NEGATIVE", "TZ3": "VIA_NEGATIVE",
    "IODINE": "INADEQUATE", "GREEN": "INADEQUATE", "NOT_CERVIX": "INADEQUATE",
}
PROMPT = (
    "This is a photo of a cervix taken for VIA screening (visual inspection after 3-5% acetic acid). "
    "Answer with exactly one word: VIA_POSITIVE if there is a distinct acetowhite lesion, "
    "VIA_NEGATIVE if there is none, or INADEQUATE if this is not a white-light acetic-acid photo "
    "of a cervix (for example Lugol iodine or a green filter)."
)


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--base-model", default=os.environ.get("VISCAN_BASE_MODEL") or "HuggingFaceTB/SmolVLM-256M-Instruct")
    p.add_argument("--epochs", type=float, default=3)
    p.add_argument("--lr", type=float, default=2e-4)
    p.add_argument("--accum", type=int, default=8, help="images per optimizer step")
    p.add_argument("--lora-r", type=int, default=16)
    p.add_argument("--image-size", type=int, default=512, help="longest side, in pixels")
    p.add_argument("--test-share", type=float, default=0.2)
    p.add_argument("--seed", type=int, default=7)
    p.add_argument("--max-train", type=int, default=0, help="use only N training images (quick tests)")
    p.add_argument("--max-test", type=int, default=0)
    p.add_argument("--eval-before", action="store_true", help="also score the untrained model")
    p.add_argument("--merge", action="store_true", help="also save adapter merged into the base (for vLLM)")
    return p.parse_args()


def load_rows(root: Path) -> list[dict]:
    manifest = next(iter(sorted(root.rglob("manifest.csv"))), None)
    if manifest is None:
        raise SystemExit(f"No manifest.csv under {root}. Pick a dataset: viscan-train datasets")
    base = manifest.parent
    rows = []
    with manifest.open() as fh:
        for row in csv.DictReader(fh):
            target = LABEL_TO_CLASS.get(row["label"])
            image = base / row["path"]
            if target and image.is_file():
                rows.append({**row, "image": image, "target": target})
    if not rows:
        raise SystemExit(f"{manifest} has no usable rows. Known labels: {sorted(LABEL_TO_CLASS)}")
    return rows


def split_by_patient(rows: list[dict], share: float, seed: int) -> tuple[list[dict], list[dict]]:
    """Whole patients go to test, chosen per class so every class is tested."""
    groups: dict[str, list[dict]] = defaultdict(list)
    for i, row in enumerate(rows):
        groups[row.get("patient") or f"row-{i}"].append(row)
    by_class: dict[str, list[str]] = defaultdict(list)
    for patient, items in groups.items():
        by_class[Counter(r["target"] for r in items).most_common(1)[0][0]].append(patient)
    rng = random.Random(seed)
    test_patients: set[str] = set()
    for patients in by_class.values():
        rng.shuffle(patients)
        test_patients.update(patients[: max(1, round(len(patients) * share))])
    train = [r for p, items in groups.items() if p not in test_patients for r in items]
    test = [r for p, items in groups.items() if p in test_patients for r in items]
    rng.shuffle(train)
    return train, test


def open_image(path: Path, size: int) -> Image.Image:
    img = Image.open(path).convert("RGB")
    img.thumbnail((size, size))
    return img


def messages(answer: str | None = None) -> list[dict]:
    convo = [{"role": "user", "content": [{"type": "image"}, {"type": "text", "text": PROMPT}]}]
    if answer is not None:
        convo.append({"role": "assistant", "content": [{"type": "text", "text": answer}]})
    return convo


def encode(processor, image, answer: str | None, device):
    text = processor.apply_chat_template(messages(answer), add_generation_prompt=answer is None)
    batch = processor(text=[text], images=[[image]], return_tensors="pt")
    return {k: v.to(device) for k, v in batch.items()}


def parse_answer(text: str) -> str:
    upper = text.upper()
    for name in CLASSES:
        if name in upper:
            return name
    if "POSITIVE" in upper:
        return "VIA_POSITIVE"
    if "NEGATIVE" in upper:
        return "VIA_NEGATIVE"
    return "INADEQUATE" if "INADEQUATE" in upper else "UNPARSED"


@torch.no_grad()
def evaluate(model, processor, rows: list[dict], size: int, device, dtype) -> dict:
    model.eval()
    confusion: dict[str, Counter] = {c: Counter() for c in CLASSES}
    started = time.time()
    for row in rows:
        batch = encode(processor, open_image(row["image"], size), None, device)
        with torch.autocast(device_type=device.type, dtype=dtype, enabled=device.type == "cuda"):
            out = model.generate(**batch, max_new_tokens=8, do_sample=False)
        reply = processor.batch_decode(out[:, batch["input_ids"].shape[1]:], skip_special_tokens=True)[0]
        confusion[row["target"]][parse_answer(reply)] += 1
    model.train()
    total = sum(sum(c.values()) for c in confusion.values())
    correct = sum(confusion[c][c] for c in CLASSES)
    recall = {c: round(confusion[c][c] / max(1, sum(confusion[c].values())), 3) for c in CLASSES}
    return {
        "accuracy": round(correct / max(1, total), 3),
        "recall": recall,
        "sensitivity_via_positive": recall["VIA_POSITIVE"],
        "confusion": {c: dict(confusion[c]) for c in CLASSES},
        "images": total,
        "seconds_per_image": round((time.time() - started) / max(1, total), 3),
    }


def main() -> None:
    args = parse_args()
    random.seed(args.seed)
    torch.manual_seed(args.seed)
    from peft import LoraConfig, get_peft_model
    from transformers import AutoProcessor

    try:
        from transformers import AutoModelForImageTextToText as AutoModel
    except ImportError:
        from transformers import AutoModelForVision2Seq as AutoModel

    rows = load_rows(data_dir())
    train, test = split_by_patient(rows, args.test_share, args.seed)
    if args.max_train:
        train = train[: args.max_train]
    if args.max_test:
        test = test[: args.max_test]
    print(f"{len(rows)} images -> train {len(train)} / test {len(test)}")
    print("train classes:", dict(Counter(r["target"] for r in train)))
    print("test classes: ", dict(Counter(r["target"] for r in test)))

    device = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    dtype = torch.bfloat16 if device.type == "cuda" and torch.cuda.is_bf16_supported() else torch.float16
    print(f"loading {args.base_model} on {device}")
    processor = AutoProcessor.from_pretrained(args.base_model)
    if hasattr(processor, "image_processor") and hasattr(processor.image_processor, "do_image_splitting"):
        processor.image_processor.do_image_splitting = False  # one tile per image: fits 4 GB
    model = AutoModel.from_pretrained(args.base_model, torch_dtype=torch.float32).to(device)

    out = output_dir()
    report: dict = {"base_model": args.base_model, "args": vars(args), "classes": CLASSES,
                    "train_images": len(train), "test_images": len(test)}
    if args.eval_before:
        report["before"] = evaluate(model, processor, test, args.image_size, device, dtype)
        print("before training:", json.dumps(report["before"]))
        log(step=0, test_accuracy=report["before"]["accuracy"],
            test_sensitivity=report["before"]["sensitivity_via_positive"])

    model.gradient_checkpointing_enable()
    model.enable_input_require_grads()
    model = get_peft_model(model, LoraConfig(
        r=args.lora_r, lora_alpha=args.lora_r * 2, lora_dropout=0.05, bias="none",
        target_modules=["q_proj", "k_proj", "v_proj", "o_proj", "gate_proj", "up_proj", "down_proj"],
    ))
    model.print_trainable_parameters()
    optim = torch.optim.AdamW((p for p in model.parameters() if p.requires_grad), lr=args.lr)

    total_images = int(len(train) * args.epochs)
    total_steps = max(1, total_images // args.accum)
    sched = torch.optim.lr_scheduler.OneCycleLR(optim, max_lr=args.lr, total_steps=total_steps, pct_start=0.1)
    model.train()
    step, running, seen, started = 0, 0.0, 0, time.time()
    for i in range(total_images):
        row = train[i % len(train)]
        if i and i % len(train) == 0:
            random.shuffle(train)
        image = open_image(row["image"], args.image_size)
        batch = encode(processor, image, row["target"], device)
        prompt_len = encode(processor, image, None, device)["input_ids"].shape[1]
        labels = batch["input_ids"].clone()
        labels[:, :prompt_len] = -100
        with torch.autocast(device_type=device.type, dtype=dtype, enabled=device.type == "cuda"):
            loss = model(**batch, labels=labels).loss / args.accum
        loss.backward()
        running += loss.item()
        seen += 1
        if seen == args.accum:
            torch.nn.utils.clip_grad_norm_(model.parameters(), 1.0)
            optim.step()
            sched.step()
            optim.zero_grad(set_to_none=True)
            step += 1
            log(step=step, loss=running, lr=sched.get_last_lr()[0], epoch=round((i + 1) / len(train), 2))
            if step % 10 == 0 or step == total_steps:
                rate = (i + 1) / (time.time() - started)
                left = (total_images - i - 1) / max(rate, 1e-6) / 60
                print(f"step {step}/{total_steps}  loss {running:.4f}  {rate:.1f} img/s  ~{left:.0f} min left", flush=True)
            running, seen = 0.0, 0
            if step >= total_steps:
                break

    report["after"] = evaluate(model, processor, test, args.image_size, device, dtype)
    print("after training:", json.dumps(report["after"]))
    log(step=step, test_accuracy=report["after"]["accuracy"],
        test_sensitivity=report["after"]["sensitivity_via_positive"])
    if device.type == "cuda":
        report["peak_gpu_memory_gb"] = round(torch.cuda.max_memory_allocated() / 2**30, 2)

    model.save_pretrained(out / "adapter")
    processor.save_pretrained(out / "adapter")
    if args.merge:
        merged = model.merge_and_unload()
        merged.save_pretrained(out / "merged", safe_serialization=True)
        processor.save_pretrained(out / "merged")
    (out / "eval.json").write_text(json.dumps(report, indent=2))
    (out / "test_split.json").write_text(json.dumps(sorted(str(r["path"]) for r in test), indent=2))
    print(f"saved adapter{' and merged model' if args.merge else ''} and eval.json to {out}")


if __name__ == "__main__":
    main()
