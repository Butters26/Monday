#!/usr/bin/env python3
"""
Teach a model from your own examples (LoRA fine-tuning), on a home GPU.

LoRA trains a small add-on next to the model's weights instead of the whole model,
so it fits in far less memory. When training is done the add-on is merged into a
normal model folder, which split_model.py, edit_model.py and the rest can use, and
which loads like any other model.

Examples file, either:
  examples.jsonl   one example per line, the model learns to give the answers:
                     {"prompt": "What's your name?", "response": "I'm Mercy."}
                   or a whole conversation:
                     {"messages": [{"role": "user", "content": "..."},
                                   {"role": "assistant", "content": "..."}]}
                   Only the answers are learned (the model isn't trained to
                   write your prompts). The model's chat template is used.
  examples.txt     plain text; blank lines separate examples. Every word is
                   learned: use it for style, knowledge, or "healing" a model
                   after pruning or assembling.

Usage:
  python train_model.py MODEL --data examples.jsonl -o my_trained
  python train_model.py MODEL --data examples.jsonl -o my_trained --4bit   # 7-9B models on an 8 GB GPU
  python train_model.py MODEL --data notes.txt --epochs 1 -o healed --test "Tell me about yourself"

MODEL can be a model folder, a Hugging Face name, or a split folder (rejoined for
you; rejoin_model.py must sit next to this file).

Output folder:
  model/      the trained model, merged and ready (unless --no-merge)
  adapter/    just the add-on, small, can be re-applied to the original
  training.json   settings, loss per step, and before/after answers

Needs: torch, transformers, peft. --4bit also needs bitsandbytes and an NVIDIA GPU.
"""

from __future__ import annotations

import argparse
import json
import math
import random
import shutil
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

# Short names of the layers LoRA attaches to, per model family. Routers ("gate") are left alone.
TARGET_NAMES = ("q_proj", "k_proj", "v_proj", "o_proj", "gate_proj", "up_proj", "down_proj",
                "c_attn", "c_proj", "c_fc", "query_key_value", "dense", "dense_h_to_4h", "dense_4h_to_h",
                "qkv_proj", "gate_up_proj", "fc1", "fc2", "Wqkv", "out_proj")


class TrainError(Exception):
    pass


def main() -> int:
    ap = argparse.ArgumentParser(description="Teach a model from your own examples (LoRA).",
                                 formatter_class=argparse.RawDescriptionHelpFormatter, epilog=__doc__)
    ap.add_argument("model", help="Model folder, Hugging Face name, or split folder")
    ap.add_argument("--data", required=True, help="examples.jsonl (prompt/response) or examples.txt (plain text)")
    ap.add_argument("-o", "--output", required=True, help="Output folder")
    ap.add_argument("--epochs", type=float, default=3, help="Passes over the examples (default 3)")
    ap.add_argument("--lr", type=float, default=2e-4, help="Learning rate (default 0.0002)")
    ap.add_argument("--rank", type=int, default=16, help="Size of the add-on (default 16; bigger learns more, uses more memory)")
    ap.add_argument("--alpha", type=float, help="Add-on strength (default 2 x rank)")
    ap.add_argument("--accumulate", type=int, default=4, help="Examples per weight update (default 4)")
    ap.add_argument("--max-length", type=int, default=1024, help="Longest example in tokens; longer ones are cut")
    ap.add_argument("--4bit", dest="four_bit", action="store_true", help="Load the model compressed to 4 bits (NVIDIA GPU)")
    ap.add_argument("--checkpointing", action="store_true", help="Use less GPU memory, train a bit slower")
    ap.add_argument("--test", action="append", default=[], help="Prompt to answer before and after training. Repeatable.")
    ap.add_argument("--no-merge", action="store_true", help="Only save the add-on, don't build the merged model")
    ap.add_argument("--seed", type=int, default=0)
    ap.add_argument("--trust-remote-code", action="store_true", help="Allow models that ship their own Python code")
    args = ap.parse_args()
    try:
        return run(args)
    except TrainError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


# --------------------------------------------------------------------------
# model and examples
# --------------------------------------------------------------------------

class Source:
    """A model folder or name, or a split folder rejoined into a temporary model folder."""

    def __init__(self, src: str, out: Path):
        self.path, self._tmp = src, None
        if not (Path(src) / "metadata.json").is_file():
            return
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        try:
            import rejoin_model
        except ImportError:
            raise TrainError(f"{src} is a split folder; training it needs rejoin_model.py next to train_model.py.")
        self._tmp = out / "_rejoined_input"
        print(f"{src} is a split folder; rejoining it first...")
        ns = argparse.Namespace(split_dir=src, output=str(self._tmp), dtype="keep", shard_size=5.0, config=None, check=None)
        import contextlib, io
        with contextlib.redirect_stdout(io.StringIO()):
            code = rejoin_model.run(ns)
        if code != 0 or not (self._tmp / "config.json").is_file():
            raise TrainError(f"{src} has no config.json in model_files/; rejoin it with --config first.")
        self.path = str(self._tmp)

    def cleanup(self):
        if self._tmp:
            shutil.rmtree(self._tmp, ignore_errors=True)


def load_model(path: str, four_bit: bool, trust: bool):
    import torch
    from transformers import AutoModelForCausalLM, AutoTokenizer
    cuda = torch.cuda.is_available()
    kwargs = {"dtype": "auto", "trust_remote_code": trust}
    if four_bit:
        if not cuda:
            raise TrainError("--4bit needs an NVIDIA GPU (CUDA). Without one, leave it off.")
        try:
            from transformers import BitsAndBytesConfig
            import bitsandbytes  # noqa: F401
        except ImportError:
            raise TrainError("--4bit needs the bitsandbytes package: pip install bitsandbytes")
        kwargs["quantization_config"] = BitsAndBytesConfig(load_in_4bit=True, bnb_4bit_quant_type="nf4",
                                                           bnb_4bit_compute_dtype=torch.bfloat16,
                                                           bnb_4bit_use_double_quant=True)
        kwargs["device_map"] = {"": 0}
    try:
        model = AutoModelForCausalLM.from_pretrained(path, **kwargs)
        tok = AutoTokenizer.from_pretrained(path, trust_remote_code=trust)
    except Exception as exc:
        raise TrainError(f"Could not load {path}: {exc}")
    if not four_bit:
        if cuda:
            model.to("cuda")
        elif model.dtype in (torch.float16, torch.bfloat16):
            model.to(torch.float32)  # CPUs train reliably only in float32
    if tok.pad_token_id is None:
        tok.pad_token = tok.eos_token or tok.unk_token
    return model, tok


def has_template(tok) -> bool:
    return bool(getattr(tok, "chat_template", None))


def build_examples(path: Path, tok, max_len: int) -> list[dict]:
    if not path.is_file():
        raise TrainError(f"No examples file at {path}.")
    text = path.read_text(encoding="utf-8")
    examples = []
    if path.suffix.lower() == ".jsonl":
        for n, line in enumerate(text.splitlines(), 1):
            if not line.strip():
                continue
            try:
                item = json.loads(line)
            except json.JSONDecodeError as exc:
                raise TrainError(f"{path.name} line {n} is not valid JSON: {exc}")
            if "messages" in item:
                msgs = item["messages"]
            elif "prompt" in item and "response" in item:
                msgs = [{"role": "user", "content": item["prompt"]}, {"role": "assistant", "content": item["response"]}]
            else:
                raise TrainError(f"{path.name} line {n} needs \"prompt\" and \"response\", or \"messages\".")
            if not msgs or msgs[-1].get("role") != "assistant":
                raise TrainError(f"{path.name} line {n}: the last message must be the assistant's answer.")
            examples.append(encode_chat(msgs, tok, max_len))
    else:
        for block in [b.strip() for b in text.split("\n\n") if b.strip()]:
            ids = tok(block)["input_ids"][:max_len]
            if tok.eos_token_id is not None and len(ids) < max_len:
                ids = ids + [tok.eos_token_id]
            examples.append({"ids": ids, "labels": list(ids)})
    examples = [e for e in examples if any(l != -100 for l in e["labels"][1:])]
    if not examples:
        raise TrainError(f"{path.name} has no usable examples.")
    return examples


def encode_chat(msgs: list[dict], tok, max_len: int) -> dict:
    """Prompt tokens are context only (label -100); the final answer is what gets learned."""
    if has_template(tok):
        prompt = tok.apply_chat_template(msgs[:-1], add_generation_prompt=True, tokenize=False)
        full = tok.apply_chat_template(msgs, tokenize=False)
    else:
        prompt = "\n".join(m["content"] for m in msgs[:-1]) + "\n"
        full = prompt + msgs[-1]["content"]
    p_ids = tok(prompt, add_special_tokens=False)["input_ids"]
    f_ids = tok(full, add_special_tokens=False)["input_ids"]
    if f_ids[:len(p_ids)] != p_ids:  # rare tokenizer edge case: fall back to tokenizing the answer alone
        f_ids = p_ids + tok(full[len(prompt):], add_special_tokens=False)["input_ids"]
    if tok.eos_token_id is not None and (not f_ids or f_ids[-1] != tok.eos_token_id):
        f_ids = f_ids + [tok.eos_token_id]
    f_ids = f_ids[:max_len]
    labels = [-100] * min(len(p_ids), len(f_ids)) + f_ids[len(p_ids):]
    return {"ids": f_ids, "labels": labels[:len(f_ids)]}


def answer(model, tok, prompt: str, max_new: int = 60) -> str:
    import torch
    if has_template(tok):
        ids = tok.apply_chat_template([{"role": "user", "content": prompt}], add_generation_prompt=True,
                                      return_tensors="pt", return_dict=True)["input_ids"]
    else:
        ids = tok(prompt + "\n", return_tensors="pt", add_special_tokens=False)["input_ids"]
    ids = ids.to(next(model.parameters()).device)
    model.eval()
    with torch.no_grad():
        out = model.generate(ids, max_new_tokens=max_new, do_sample=False, pad_token_id=tok.pad_token_id)
    return tok.decode(out[0, ids.shape[1]:], skip_special_tokens=True).strip()


def lora_targets(model) -> list[str]:
    import torch
    found = set()
    for name, module in model.named_modules():
        short = name.rsplit(".", 1)[-1]
        if short in TARGET_NAMES and ("Linear" in type(module).__name__ or "Conv1D" in type(module).__name__
                                      or isinstance(module, torch.nn.Linear)):
            found.add(short)
    if not found:
        raise TrainError("Found no layers to attach the add-on to in this model family.")
    return sorted(found)


# --------------------------------------------------------------------------
# training
# --------------------------------------------------------------------------

def run(args) -> int:
    import torch
    from peft import LoraConfig, get_peft_model
    random.seed(args.seed)
    torch.manual_seed(args.seed)

    out = Path(args.output).resolve()
    if out.exists() and any(p.name != "_rejoined_input" for p in out.iterdir()):
        raise TrainError(f"{out} already exists and is not empty. Pick another -o.")
    out.mkdir(parents=True, exist_ok=True)
    source = Source(args.model, out)
    try:
        model, tok = load_model(source.path, args.four_bit, args.trust_remote_code)
        examples = build_examples(Path(args.data), tok, args.max_length)
        device = next(model.parameters()).device
        print(f"Model: {args.model}  |  {len(examples)} examples  |  device: {device}  |  "
              f"{'4-bit' if args.four_bit else str(model.dtype).replace('torch.', '')}")

        before = {p: answer(model, tok, p) for p in args.test}

        if args.four_bit:
            from peft import prepare_model_for_kbit_training
            model = prepare_model_for_kbit_training(model, use_gradient_checkpointing=args.checkpointing)
        elif args.checkpointing:
            model.gradient_checkpointing_enable()
            model.enable_input_require_grads()
        targets = lora_targets(model)
        config = LoraConfig(r=args.rank, lora_alpha=args.alpha or 2 * args.rank, lora_dropout=0.0,
                            target_modules=targets, task_type="CAUSAL_LM",
                            fan_in_fan_out=any(t in ("c_attn", "c_proj", "c_fc") for t in targets))
        model = get_peft_model(model, config)
        trainable = sum(p.numel() for p in model.parameters() if p.requires_grad)
        total = sum(p.numel() for p in model.parameters())
        print(f"Add-on attached to: {', '.join(targets)}  ({trainable:,} trainable of {total:,} weights, "
              f"{trainable / total * 100:.2f}%)")

        params = [p for p in model.parameters() if p.requires_grad]
        opt = torch.optim.AdamW(params, lr=args.lr, weight_decay=0.0)
        steps_total = max(1, math.ceil(len(examples) * args.epochs / args.accumulate))
        warmup = max(1, steps_total // 20)
        sched = torch.optim.lr_scheduler.LambdaLR(
            opt, lambda s: min(1.0, (s + 1) / warmup) * max(0.0, 1 - s / steps_total) if s >= warmup else (s + 1) / warmup)

        order, history, step, seen, running, started = [], [], 0, 0, [], time.time()
        n_items = int(len(examples) * args.epochs)
        model.train()
        for i in range(n_items):
            if not order:
                order = list(range(len(examples)))
                random.shuffle(order)
            ex = examples[order.pop()]
            ids = torch.tensor([ex["ids"]], device=device)
            labels = torch.tensor([ex["labels"]], device=device)
            loss = model(input_ids=ids, labels=labels).loss
            if not torch.isfinite(loss):
                raise TrainError("Training went unstable (loss is not a number). Try a lower --lr.")
            (loss / args.accumulate).backward()
            running.append(loss.item())
            seen += 1
            if seen % args.accumulate == 0 or i == n_items - 1:
                torch.nn.utils.clip_grad_norm_(params, 1.0)
                opt.step()
                sched.step()
                opt.zero_grad(set_to_none=True)
                step += 1
                avg = sum(running) / len(running)
                history.append({"step": step, "examples_seen": seen, "loss": round(avg, 5)})
                running = []
                if step == 1 or step % max(1, steps_total // 20) == 0 or step == steps_total:
                    print(f"  step {step}/{steps_total}  loss {avg:.4f}  ({time.time() - started:.0f}s)")
        model.eval()
        after = {p: answer(model, tok, p) for p in args.test}

        (out / "adapter").mkdir(exist_ok=True)
        model.save_pretrained(out / "adapter")
        tok.save_pretrained(out / "adapter")
        merged_path = None
        if not args.no_merge:
            merged_path = merge(model, args, source.path, out)
        report = {
            "when": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "model": args.model, "data": str(Path(args.data).resolve()), "examples": len(examples),
            "settings": {k: getattr(args, k) for k in ("epochs", "lr", "rank", "alpha", "accumulate", "max_length", "four_bit", "seed")},
            "targets": targets, "trainable_weights": trainable, "loss": history,
            "tests": [{"prompt": p, "before": before[p], "after": after[p]} for p in args.test],
        }
        (out / "training.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    finally:
        source.cleanup()

    print(f"\nLoss went from {history[0]['loss']:.4f} to {history[-1]['loss']:.4f} (lower = learned more of your examples)")
    for p in args.test:
        print(f"\n> {p}\n  before: {before[p][:300]}\n  after:  {after[p][:300]}")
    print(f"\nSaved: {out / 'adapter'} (the add-on)" + (f", {merged_path} (the trained model)" if merged_path else ""))
    if merged_path:
        print(f"Use it like any model, e.g.: python split_model.py {merged_path} -o trained_split --keep-dtype")
    return 0


def merge(model, args, base_path: str, out: Path) -> Path:
    """Fold the add-on into the weights and save a normal model folder, in the original number type."""
    import torch
    from transformers import AutoModelForCausalLM, AutoTokenizer
    from peft import PeftModel
    dest = out / "model"
    if args.four_bit:
        # 4-bit weights can't hold the merged result exactly: rebuild from the full-precision original.
        print("Merging into a full-precision copy of the original (needs about the model's size in RAM)...")
        base = AutoModelForCausalLM.from_pretrained(base_path, dtype="auto", trust_remote_code=args.trust_remote_code)
        merged = PeftModel.from_pretrained(base, out / "adapter").merge_and_unload()
    else:
        merged = model.merge_and_unload()
    original_dtype = getattr(merged.config, "dtype", None) or getattr(merged.config, "torch_dtype", None)
    if isinstance(original_dtype, str):
        original_dtype = getattr(torch, original_dtype, None)
    if original_dtype is not None:
        merged.to(original_dtype)
    merged.to("cpu").save_pretrained(dest, safe_serialization=True)
    AutoTokenizer.from_pretrained(base_path, trust_remote_code=args.trust_remote_code).save_pretrained(dest)
    return dest


if __name__ == "__main__":
    sys.exit(main())
