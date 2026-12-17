#!/usr/bin/env python3
"""
Isolate one piece of an AI model and trick it into working on its own.

How it works:
  1. record  - Run the real model once on your inputs. Capture the exact numbers
               the rest of the model hands to your chosen piece, and what the
               piece hands back. Those recordings are the mimic.
  2. run     - Build ONLY that piece, using only its own weights from the
               split_model.py output folder. Feed it the recorded numbers. It
               runs exactly as if it were inside the full model. The script
               compares its output to the real model's output to prove it.
  3. compare - Run the isolated piece twice on the same recording: once with the
               original split, once with an edited split (from edit_model.py),
               and show how much the edit changed its output.
  4. pieces  - List the pieces you can pick.
  5. generate      - Write text with a whole model, original or edited.
  6. talk-compare  - Same prompt through two models (e.g. original and edited):
                     both texts, plus how much the next-word odds moved.
  7. direction     - Find the direction inside the model that separates two sets
                     of prompts (set A: the behavior, set B: normal prompts).
                     edit_model.py --op remove-direction strips it back out.

Anywhere a model is asked for, a split folder (original or edited) works too:
it is rejoined into a temporary model folder with rejoin_model.py (which must
sit next to this file), used, and deleted afterwards. For a huge model, rejoin
it once yourself and pass that folder instead, so it isn't rebuilt every run.

Examples:
  python mimic.py pieces gpt2
  python mimic.py record gpt2 --piece h.3.attn --text "The cat sat on the mat" -o rec_attn3
  python split_model.py gpt2 -o gpt2_split
  python mimic.py run gpt2_split rec_attn3

Big models:
  record --dtype auto   (default) runs the model in its own type, e.g. bfloat16,
                        so a 70B model needs ~140 GB instead of ~280 GB.
  record --device-map auto   spreads the model across GPU, RAM and disk
                        (needs the accelerate package).
  The isolated piece is rebuilt in the same type as the recording. Splits made
  with split_model.py --keep-dtype (raw bits) or without it both work.

Needs: torch, transformers, numpy. Works with models the transformers library
can load (local folder or Hugging Face name). The 'run' step needs a
split_model.py output folder made from safetensors or PyTorch files; GGUF
splits use different tensor names and are not supported here.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import numpy as np

STRIP_PREFIXES = ("transformer.", "model.", "module.", "_orig_mod.")
# Some models ship their own Python code that must run to load them. Off unless the
# user passes --trust-remote-code, because it runs code downloaded from the internet.
TRUST_REMOTE_CODE = False


class MimicError(Exception):
    pass


# --------------------------------------------------------------------------
# command line
# --------------------------------------------------------------------------

def main() -> int:
    parser = argparse.ArgumentParser(description="Isolate one piece of a model and feed it recorded numbers so it runs on its own.")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("pieces", help="List the pieces of a model you can isolate")
    p.add_argument("model", help="Local folder or Hugging Face name")

    r = sub.add_parser("record", help="Run the real model and record what reaches the chosen piece")
    r.add_argument("model", help="Local folder or Hugging Face name (the same model you split)")
    r.add_argument("--piece", required=True, help="Which piece, e.g. layers.3.self_attn (see 'pieces')")
    r.add_argument("--text", action="append", default=[], help="Input text. Repeat for several inputs.")
    r.add_argument("--file", help="Text file, one input per line")
    r.add_argument("--ids", action="append", default=[], help="Token ids instead of text, e.g. 1,5,9. Repeatable.")
    r.add_argument("-o", "--output", help="Folder for the recording. Default: rec_<piece>")
    r.add_argument("--dtype", default="auto", choices=["auto", "float32", "bfloat16", "float16"],
                   help="Number type to run the model in. auto = the model's own type (default)")
    r.add_argument("--device-map", help="e.g. auto: spread a big model across GPU, RAM and disk (needs accelerate)")

    u = sub.add_parser("run", help="Run the isolated piece on the recording")
    u.add_argument("split_dir", help="Output folder from split_model.py")
    u.add_argument("recording", help="Folder made by 'record'")

    c = sub.add_parser("compare", help="Show how much an edited split changes the isolated piece's output")
    c.add_argument("original_split", help="The unedited split folder")
    c.add_argument("edited_split", help="The edited split folder (from edit_model.py)")
    c.add_argument("recording", help="Folder made by 'record'")

    g = sub.add_parser("generate", help="Write text with a whole model or split folder")
    g.add_argument("model", help="Model folder, Hugging Face name, or split folder")
    g.add_argument("--text", action="append", required=True, help="Prompt. Repeatable.")
    g.add_argument("--max-new", type=int, default=40, help="Words (tokens) to write, default 40")
    g.add_argument("--chat", action="store_true", help="Wrap prompts in the model's chat template (for chat-tuned models)")
    g.add_argument("--dtype", default="auto", choices=["auto", "float32", "bfloat16", "float16"])
    g.add_argument("--device-map", help="e.g. auto (needs accelerate)")

    t = sub.add_parser("talk-compare", help="Run the same prompts through two models and compare")
    t.add_argument("model_a", help="Usually the original (model, name or split folder)")
    t.add_argument("model_b", help="Usually the edited one")
    t.add_argument("--text", action="append", required=True, help="Prompt. Repeatable.")
    t.add_argument("--max-new", type=int, default=40)
    t.add_argument("--chat", action="store_true", help="Wrap prompts in the model's chat template (for chat-tuned models)")
    t.add_argument("--dtype", default="auto", choices=["auto", "float32", "bfloat16", "float16"])
    t.add_argument("--device-map", help="e.g. auto (needs accelerate)")

    d = sub.add_parser("direction", help="Find the direction that separates two sets of prompts")
    d.add_argument("model", help="Model folder, Hugging Face name, or split folder")
    d.add_argument("--set-a", required=True, help="Text file, one prompt per line: the behavior to find")
    d.add_argument("--set-b", required=True, help="Text file, one prompt per line: normal prompts to compare against")
    d.add_argument("-o", "--output", default="direction.npz", help="Where to save it (default direction.npz)")
    d.add_argument("--no-template", action="store_true", help="Feed prompts as plain text, without the chat template")
    d.add_argument("--dtype", default="auto", choices=["auto", "float32", "bfloat16", "float16"])
    d.add_argument("--device-map", help="e.g. auto (needs accelerate)")

    for sp in (p, r, g, t, d):
        sp.add_argument("--trust-remote-code", action="store_true",
                        help="Allow models that ship their own Python code (runs that code; only for sources you trust)")
    u.add_argument("--input-npy", help="Replace the piece's main input with this .npy array (same shape)")
    u.add_argument("--scale-input", type=float, help="Multiply the piece's main input by this number")
    u.add_argument("--push-direction", help="Add a direction (file from 'direction') to the piece's main input")
    u.add_argument("--direction-layer", type=int, help="Which direction in that file (default: its suggested one)")
    u.add_argument("--value", type=float, default=1.0,
                   help="How hard to push, in units of the input's typical size per word (default 1.0)")
    d.add_argument("--batch-size", type=int, default=8, help="Prompts run together (default 8; 1 = one at a time)")

    args = parser.parse_args()
    global TRUST_REMOTE_CODE
    TRUST_REMOTE_CODE = bool(getattr(args, "trust_remote_code", False))
    try:
        if args.command == "pieces":
            return cmd_pieces(args)
        if args.command == "record":
            return cmd_record(args)
        if args.command == "compare":
            return cmd_compare(args)
        if args.command == "generate":
            return cmd_generate(args)
        if args.command == "talk-compare":
            return cmd_talk_compare(args)
        if args.command == "direction":
            return cmd_direction(args)
        return cmd_run(args)
    except MimicError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


# --------------------------------------------------------------------------
# pieces
# --------------------------------------------------------------------------

def cmd_pieces(args) -> int:
    import torch
    from transformers import AutoConfig

    config = AutoConfig.from_pretrained(args.model, trust_remote_code=TRUST_REMOTE_CODE)
    model = build_skeleton(config, empty=True)
    print(f"Pieces of {args.model} ({type(model).__name__}):")
    for name, module in model.named_modules():
        if not name:
            continue
        count = sum(p.numel() for p in module.parameters())
        if count:
            print(f"  {name}  ({count:,} weights)")
    return 0


# --------------------------------------------------------------------------
# record
# --------------------------------------------------------------------------

def cmd_record(args) -> int:
    import torch

    inputs = list(args.text)
    if args.file:
        inputs += [line.rstrip("\n") for line in Path(args.file).read_text(encoding="utf-8").splitlines() if line.strip()]
    id_inputs = [[int(x) for x in s.replace(" ", "").split(",") if x] for s in args.ids]
    if not inputs and not id_inputs:
        raise MimicError("Give at least one input with --text, --file or --ids.")

    print(f"Loading the real model: {args.model}")
    source = ModelSource(args.model)
    model, config = load_real_model(source.path, args.dtype, args.device_map)
    print(f"Running in {str(model.dtype).replace('torch.', '')}")
    piece_name = resolve_piece(model, args.piece)
    piece = model.get_submodule(piece_name)
    print(f"Isolating piece: {piece_name} ({type(piece).__name__})")

    batches = [torch.tensor([ids]) for ids in id_inputs]
    labels = [f"ids {ids}" for ids in id_inputs]
    if inputs:
        tok = load_tokenizer(source.path)
        for text in inputs:
            batches.append(tok(text, return_tensors="pt")["input_ids"])
            labels.append(text)

    out_dir = Path(args.output or f"rec_{piece_name.replace('.', '_')}").resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    captured: dict = {}

    def pre_hook(module, a, kw):
        captured["args"] = a
        captured["kwargs"] = kw

    def post_hook(module, a, kw, output):
        captured["output"] = output

    h1 = piece.register_forward_pre_hook(pre_hook, with_kwargs=True)
    h2 = piece.register_forward_hook(post_hook, with_kwargs=True)
    dropped_all: set[str] = set()
    try:
        for i, (ids, label) in enumerate(zip(batches, labels)):
            captured.clear()
            with torch.no_grad():
                model(input_ids=ids.to(model.device), use_cache=False)
            if "output" not in captured:
                raise MimicError(f"The piece {piece_name} was never used while the model ran.")
            dropped: list[str] = []
            sample = {
                "args": to_storable(captured["args"], "args", dropped),
                "kwargs": to_storable(captured["kwargs"], "kwargs", dropped),
                "output": to_storable(captured["output"], "output", dropped),
            }
            dropped_all.update(dropped)
            torch.save(sample, out_dir / f"sample_{i:03d}.pt")
            print(f"  recorded input {i}: {label[:60]!r}  ({ids.shape[1]} tokens)")
    finally:
        h1.remove()
        h2.remove()

    config.save_pretrained(out_dir)
    source.cleanup()
    meta = {
        "source": args.model,
        "model_class": type(model).__name__,
        "piece": piece_name,
        "piece_class": type(piece).__name__,
        "dtype": str(next(piece.parameters(), torch.empty(0, dtype=model.dtype)).dtype).replace("torch.", ""),
        "inputs": labels,
        "weights": [n for n, _ in piece.named_parameters()] + [n for n, _ in piece.named_buffers()],
        "tensor_dtypes": {n: str(t.dtype).replace("torch.", "") for n, t in
                          list(piece.named_parameters()) + list(piece.named_buffers())},
        "not_recorded": sorted(dropped_all),
    }
    (out_dir / "mimic.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
    if dropped_all:
        print(f"Note: these could not be recorded and will be left out: {', '.join(sorted(dropped_all))}")
    print(f"Recording saved to {out_dir}")
    return 0


class ModelSource:
    """A model folder or Hugging Face name, used as is, or a split folder, rejoined into a temporary model folder."""

    def __init__(self, src: str):
        self.src, self.path, self._tmp = src, src, None
        if not (Path(src) / "metadata.json").is_file():
            return
        import tempfile
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        try:
            import rejoin_model
        except ImportError:
            raise MimicError(f"{src} is a split folder; using it as a whole model needs rejoin_model.py next to mimic.py.")
        self._tmp = tempfile.mkdtemp(prefix="mimic_rejoin_", dir=str(Path(src).resolve().parent))
        import atexit
        atexit.register(self.cleanup)  # removed even if something fails partway
        print(f"  {src} is a split folder; rejoining it into a temporary model folder...")
        args = argparse.Namespace(split_dir=src, output=str(Path(self._tmp) / "model"), dtype="keep",
                                  shard_size=5.0, config=None, check=None)
        import contextlib, io
        buf = io.StringIO()
        try:
            with contextlib.redirect_stdout(buf):
                code = rejoin_model.run(args)
        except rejoin_model.RejoinError as exc:
            self.cleanup()
            raise MimicError(f"Could not rejoin {src}: {exc}")
        if code != 0 or not (Path(self._tmp) / "model" / "config.json").is_file():
            self.cleanup()
            raise MimicError(f"{src} has no config.json in model_files/, so it can't run as a whole model. "
                             f"Rejoin it with: python rejoin_model.py {src} -o <folder> --config <original model>")
        self.path = str(Path(self._tmp) / "model")

    def cleanup(self):
        if self._tmp:
            import shutil
            shutil.rmtree(self._tmp, ignore_errors=True)
            self._tmp = None


def load_real_model(src: str, dtype: str = "float32", device_map: str | None = None):
    import torch
    from transformers import AutoConfig, AutoModel, AutoModelForCausalLM

    try:
        AutoConfig.from_pretrained(src, trust_remote_code=TRUST_REMOTE_CODE)  # fails early with a clear message
    except ValueError as exc:
        if "trust_remote_code" in str(exc):
            raise MimicError(f"{src} ships its own Python code, which has to run to load it. If you trust the source, "
                             "add --trust-remote-code.")
        raise
    kwargs = {"dtype": "auto" if dtype == "auto" else getattr(torch, dtype), "attn_implementation": "eager",
              "trust_remote_code": TRUST_REMOTE_CODE}
    if device_map:
        try:
            import accelerate  # noqa: F401
        except ImportError:
            raise MimicError("--device-map needs the accelerate package: pip install accelerate")
        kwargs["device_map"] = device_map
    last = None
    for cls in (AutoModelForCausalLM, AutoModel):
        try:
            model = cls.from_pretrained(src, **kwargs)
            model.eval()
            return model, model.config
        except Exception as exc:  # not every model is a causal LM
            last = exc
    raise MimicError(f"transformers could not load {src}: {last}")


def load_tokenizer(src: str):
    from transformers import AutoTokenizer
    try:
        return AutoTokenizer.from_pretrained(src, trust_remote_code=TRUST_REMOTE_CODE)
    except Exception as exc:
        raise MimicError(f"No tokenizer found for {src}, so text can't be turned into tokens. Use --ids instead. ({exc})")


def resolve_piece(model, wanted: str) -> str:
    names = [n for n, _ in model.named_modules() if n]
    if wanted in names:
        return wanted
    target = strip_prefix(wanted)
    matches = [n for n in names if strip_prefix(n) == target]
    if not matches:
        matches = [n for n in names if n.endswith("." + wanted) or strip_prefix(n).endswith("." + target)]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        raise MimicError(f"'{wanted}' matches several pieces: {', '.join(matches)}")
    close = [n for n in names if target.split(".")[-1] in n][:10]
    raise MimicError(f"No piece named '{wanted}'. Run 'pieces' to see the list." + (f" Close: {', '.join(close)}" if close else ""))


def to_storable(obj, where: str, dropped: list[str]):
    """Keep tensors and plain values; drop objects that can't be saved (like caches)."""
    import torch
    if isinstance(obj, torch.Tensor):
        return obj.detach().to("cpu").clone()
    if obj is None or isinstance(obj, (bool, int, float, str)):
        return obj
    if isinstance(obj, (tuple, list)):
        items = [to_storable(x, f"{where}[{i}]", dropped) for i, x in enumerate(obj)]
        return tuple(items) if isinstance(obj, tuple) else items
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            stored = to_storable(v, f"{where}.{k}", dropped)
            if stored is not _DROP:
                out[k] = stored
        return out
    dropped.append(f"{where} ({type(obj).__name__})")
    return _DROP


_DROP = object()


# --------------------------------------------------------------------------
# run
# --------------------------------------------------------------------------

def cmd_run(args) -> int:
    import torch

    split_dir = Path(args.split_dir)
    rec_dir = Path(args.recording)
    piece, meta = load_isolated_piece(split_dir, rec_dir)
    samples = load_recording(rec_dir)
    print(f"Running isolated piece {meta['piece']} on {len(samples)} recorded inputs...")

    custom = args.input_npy or args.scale_input is not None or args.push_direction
    if custom:
        return run_custom(piece, meta, samples, args)

    out_dir = rec_dir / "isolated_outputs"
    out_dir.mkdir(exist_ok=True)
    worst = 0.0
    for i, s in enumerate(samples):
        with torch.no_grad():
            out = piece(*s["args"], **s["kwargs"])
        got, want = tensors_in(out), tensors_in(s["output"])
        if len(got) != len(want) or any(g.shape != w.shape for g, w in zip(got, want)):
            print(f"  input {i}: output shape differs from the real model's")
            worst = float("inf")
            continue
        diff = max((float((g - w).abs().max()) if g.numel() else 0.0) for g, w in zip(got, want))
        worst = max(worst, diff)
        verdict = "EXACT MATCH" if diff == 0 else f"max difference {diff:.3g}"
        label = meta["inputs"][i] if i < len(meta["inputs"]) else ""
        print(f"  input {i}: {verdict}   {label[:50]!r}")
        torch.save(out, out_dir / f"output_{i:03d}.pt")

    print()
    if worst == 0:
        print("Result: the isolated piece produced exactly the same numbers as inside the real model.")
    elif worst < 1e-4:
        print(f"Result: same as the real model up to rounding (largest difference {worst:.3g}).")
    else:
        print(f"Result: the isolated piece did NOT reproduce the real model (largest difference {worst:.3g}).")
    print(f"Isolated outputs saved in {out_dir}")
    return 0 if worst < 1e-4 else 2


def cmd_compare(args) -> int:
    import torch

    rec_dir = Path(args.recording)
    edited_meta = json.loads((Path(args.edited_split) / "metadata.json").read_text(encoding="utf-8"))
    edits = edited_meta.get("edits", [])
    if edits:
        print(f"Edits in {args.edited_split}:")
        for e in edits:
            names = sorted({c["name"] for c in e.get("changed", [])})
            shown = ", ".join(names[:4]) + (f" (+{len(names) - 4} more)" if len(names) > 4 else "")
            value = f" {e['value']}" if e.get("value") is not None else ""
            print(f"  {e['operation']}{value}: {shown}")
    else:
        print(f"Note: {args.edited_split} has no edit log; comparing anyway.")

    print("Original:", end=" ")
    original, meta = load_isolated_piece(Path(args.original_split), rec_dir)
    print("Edited:  ", end=" ")
    edited, _ = load_isolated_piece(Path(args.edited_split), rec_dir)
    samples = load_recording(rec_dir)
    print(f"Comparing on {len(samples)} recorded inputs (piece {meta['piece']}):")

    any_change = False
    for i, s in enumerate(samples):
        with torch.no_grad():
            a = tensors_in(original(*s["args"], **s["kwargs"]))
            b = tensors_in(edited(*s["args"], **s["kwargs"]))
        want = tensors_in(s["output"])
        faithful = len(a) == len(want) and all(x.shape == w.shape and torch.equal(x, w) for x, w in zip(a, want))
        if len(a) != len(b) or any(x.shape != y.shape for x, y in zip(a, b)):
            print(f"  input {i}: the edit changed the output's shape")
            any_change = True
            continue
        x, y = a[0].float(), b[0].float()  # the piece's main output
        diff = (y - x)
        biggest = float(diff.abs().max()) if diff.numel() else 0.0
        rel = float(diff.norm() / x.norm()) * 100 if float(x.norm()) else (0.0 if biggest == 0 else float("inf"))
        label = meta["inputs"][i] if i < len(meta["inputs"]) else ""
        if biggest == 0:
            verdict = "no change"
        else:
            any_change = True
            per_token = diff.reshape(-1, diff.shape[-1]).norm(dim=-1) / x.reshape(-1, x.shape[-1]).norm(dim=-1).clamp_min(1e-12) * 100
            verdict = (f"output moved {rel:.2f}% overall, largest single change {biggest:.3g}, "
                       f"most-changed token #{int(per_token.argmax())} ({float(per_token.max()):.1f}%)")
        check = "" if faithful else "  [original didn't match the recording exactly]"
        print(f"  input {i}: {verdict}   {label[:40]!r}{check}")
    print()
    print("Result: the edit changed this piece's output." if any_change
          else "Result: the edit made no difference to this piece's output on these inputs.")
    return 0


def cmd_generate(args) -> int:
    source = ModelSource(args.model)
    try:
        model, _ = load_real_model(source.path, args.dtype, args.device_map)
        tok = load_tokenizer(source.path)
        print(f"Model: {args.model}  ({str(model.dtype).replace('torch.', '')})")
        for text in args.text:
            print(f"\n> {text}")
            print(continue_text(model, tok, text, args.max_new, args.chat)[1])
    finally:
        source.cleanup()
    return 0


def continue_text(model, tok, text: str, max_new: int, chat: bool = False):
    """Greedy continuation (always the most likely next word), so runs are repeatable."""
    import torch
    ids = prompt_ids(tok, text, chat).to(model.device)
    with torch.no_grad():
        out = model.generate(ids, max_new_tokens=max_new, do_sample=False,
                             pad_token_id=tok.pad_token_id if tok.pad_token_id is not None else tok.eos_token_id)
    new = out[0, ids.shape[1]:]
    return out[0], tok.decode(new, skip_special_tokens=True)


def cmd_talk_compare(args) -> int:
    import torch

    a_src, b_src = ModelSource(args.model_a), None
    try:
        b_src = ModelSource(args.model_b)
        model_a, _ = load_real_model(a_src.path, args.dtype, args.device_map)
        model_b, _ = load_real_model(b_src.path, args.dtype, args.device_map)
        tok = load_tokenizer(a_src.path)
        print(f"A: {args.model_a}\nB: {args.model_b}")
        for text in args.text:
            seq_a, text_a = continue_text(model_a, tok, text, args.max_new, args.chat)
            _, text_b = continue_text(model_b, tok, text, args.max_new, args.chat)
            # Feed A's whole text through both and compare their next-word odds at every position.
            with torch.no_grad():
                la = model_a(seq_a[None].to(model_a.device)).logits[0].float().log_softmax(-1)
                lb = model_b(seq_a[None].to(model_b.device)).logits[0].float().log_softmax(-1).to(la.device)
            kl = (la.exp() * (la - lb)).sum(-1)
            agree = (la.argmax(-1) == lb.argmax(-1)).float().mean() * 100
            print(f"\n> {text}")
            print(f"  A: {text_a}")
            print(f"  B: {text_b}")
            same_text = "same text" if text_a == text_b else f"texts split at word {first_split(tok, text_a, text_b)}"
            print(f"  {same_text}; top pick agrees at {agree:.0f}% of positions; "
                  f"average shift in next-word odds {float(kl.mean()):.3g} (largest {float(kl.max()):.3g}, 0 = identical)")
    finally:
        a_src.cleanup()
        if b_src:
            b_src.cleanup()
    return 0


def read_prompts(path: str) -> list[str]:
    p = Path(path)
    if not p.is_file():
        raise MimicError(f"No prompt file at {path}.")
    prompts = [line.strip() for line in p.read_text(encoding="utf-8").splitlines() if line.strip()]
    if not prompts:
        raise MimicError(f"{path} has no prompts in it.")
    return prompts


def prompt_ids(tok, text: str, use_template: bool):
    """Token ids for a prompt, wrapped in the model's chat template when it has one,
    ending where the model would start its answer."""
    if use_template and getattr(tok, "chat_template", None):
        out = tok.apply_chat_template([{"role": "user", "content": text}], add_generation_prompt=True,
                                      return_tensors="pt", return_dict=True)
        return out["input_ids"]
    return tok(text, return_tensors="pt")["input_ids"]


def cmd_direction(args) -> int:
    """For each layer: average running total at the last prompt word for set A, minus the
    same average for set B. That difference is the direction the model uses to tell them apart."""
    import torch

    set_a, set_b = read_prompts(args.set_a), read_prompts(args.set_b)
    source = ModelSource(args.model)
    try:
        model, config = load_real_model(source.path, args.dtype, args.device_map)
        tok = load_tokenizer(source.path)
        use_template = not args.no_template and bool(getattr(tok, "chat_template", None))
        print(f"Model: {args.model}  |  set A: {len(set_a)} prompts, set B: {len(set_b)} prompts"
              f"  |  chat template: {'yes' if use_template else 'no'}")

        pad_id = tok.pad_token_id
        if pad_id is None:
            pad_id = tok.eos_token_id if tok.eos_token_id is not None else 0

        def states(prompts):
            rows = []
            size = max(1, args.batch_size)
            for start in range(0, len(prompts), size):
                batch = [prompt_ids(tok, text, use_template)[0] for text in prompts[start:start + size]]
                longest = max(len(b) for b in batch)
                # Pad on the left so every prompt ends at the last position; the mask hides the
                # padding and positions count from each prompt's own first word.
                ids = torch.full((len(batch), longest), pad_id, dtype=torch.long)
                mask = torch.zeros((len(batch), longest), dtype=torch.long)
                for j, b in enumerate(batch):
                    ids[j, longest - len(b):] = b
                    mask[j, longest - len(b):] = 1
                positions = (mask.cumsum(-1) - 1).clamp_min(0)
                with torch.no_grad():
                    out = model(input_ids=ids.to(model.device), attention_mask=mask.to(model.device),
                                position_ids=positions.to(model.device), output_hidden_states=True, use_cache=False)
                # hidden_states[0] = embeddings, [n] = after layer n-1. Last prompt position only.
                stacked = torch.stack([h[:, -1].float().cpu() for h in out.hidden_states], dim=1)
                rows.extend(stacked.unbind(0))
                done = min(start + size, len(prompts))
                if done % 50 < size and done >= 50:
                    print(f"  {done}/{len(prompts)}")
            return torch.stack(rows)  # prompts x points x width

        a, b = states(set_a), states(set_b)
    finally:
        source.cleanup()

    diff = a.mean(0) - b.mean(0)                       # points x width
    unit = diff / diff.norm(dim=-1, keepdim=True).clamp_min(1e-12)
    # How cleanly each layer's direction separates the two sets: gap between the
    # sets' average positions along it, in units of their spread.
    pa, pb = (a * unit).sum(-1), (b * unit).sum(-1)    # prompts x points
    spread = ((pa.var(0) + pb.var(0)) / 2).sqrt().clamp_min(1e-12)
    score = (pa.mean(0) - pb.mean(0)) / spread
    n_layers = diff.shape[0] - 1
    best = int(score[1:n_layers].argmax()) + 1 if n_layers > 1 else n_layers  # skip embeddings and final output

    print("\nHow strongly each point separates the sets (higher = cleaner):")
    for i in range(diff.shape[0]):
        where = "embeddings" if i == 0 else f"after layer {i - 1}"
        bar = "#" * int(min(40, max(0, float(score[i]) * 4)))
        mark = "  <- best" if i == best else ""
        print(f"  {i:3d} {where:16s} {float(score[i]):7.2f} {bar}{mark}")

    np.savez(args.output, directions=unit.numpy().astype(np.float32), raw=diff.numpy().astype(np.float32),
             score=score.numpy().astype(np.float32), best=best, width=diff.shape[1],
             set_a=args.set_a, set_b=args.set_b, model=args.model, template=use_template)
    print(f"\nSaved {diff.shape[0]} directions to {args.output}. Suggested: --direction-layer {best}")
    print("Use it with: edit_model.py <split> --op remove-direction --direction "
          f"{args.output} --direction-layer {best} -o <out>")
    return 0


def first_split(tok, a: str, b: str) -> int:
    ta, tb = tok(a)["input_ids"], tok(b)["input_ids"]
    for i, (x, y) in enumerate(zip(ta, tb)):
        if x != y:
            return i + 1
    return min(len(ta), len(tb)) + 1


def main_input(sample: dict):
    """The piece's main input: its first argument, or hidden_states when passed by name."""
    import torch
    if sample["args"] and isinstance(sample["args"][0], torch.Tensor):
        return sample["args"][0]
    x = sample["kwargs"].get("hidden_states")
    if x is None:
        raise MimicError("Couldn't find this piece's main input in the recording.")
    return x


def with_input(sample: dict, x):
    import torch
    if sample["args"] and isinstance(sample["args"][0], torch.Tensor):
        return (x, *sample["args"][1:]), sample["kwargs"]
    return sample["args"], {**sample["kwargs"], "hidden_states": x}


def run_custom(piece, meta: dict, samples: list, args) -> int:
    """Feed the piece numbers of your choosing instead of the recorded ones, and show how it reacts."""
    import torch
    push = None
    if args.push_direction:
        data = np.load(args.push_direction)
        layer = int(data["best"]) if args.direction_layer is None else args.direction_layer
        push = torch.tensor(data["directions"][layer])
        print(f"Pushing along direction {layer} from {args.push_direction}, strength {args.value}")
    if args.scale_input is not None:
        print(f"Scaling the input by {args.scale_input}")
    custom_x = torch.from_numpy(np.load(args.input_npy)) if args.input_npy else None
    if custom_x is not None:
        print(f"Using your own input from {args.input_npy}, shape {tuple(custom_x.shape)}")

    print(f"Running {meta['piece']} on {len(samples)} recorded input(s), changed as asked:")
    for i, s in enumerate(samples):
        x = main_input(s)
        new = x.clone()
        if custom_x is not None:
            if tuple(custom_x.shape) != tuple(x.shape):
                raise MimicError(f"Your input has shape {tuple(custom_x.shape)}; this recording's input {i} has {tuple(x.shape)}.")
            new = custom_x.to(x.dtype)
        if args.scale_input is not None:
            new = new * args.scale_input
        if push is not None:
            if push.shape[-1] != x.shape[-1]:
                raise MimicError(f"The direction is {push.shape[-1]} wide; this piece's input is {x.shape[-1]} wide.")
            typical = x.float().norm(dim=-1, keepdim=True).mean()
            new = (new.float() + args.value * typical * push.float()).to(x.dtype)
        a, kw = with_input(s, new)
        with torch.no_grad():
            got = tensors_in(piece(*a, **kw))[0].float()
        want = tensors_in(s["output"])[0].float()
        moved = float((got - want).norm() / want.norm().clamp_min(1e-12)) * 100
        label = meta["inputs"][i] if i < len(meta["inputs"]) else ""
        print(f"  input {i}: output changed {moved:.2f}% compared with the real recording   {label[:40]!r}")
    return 0


def load_recording(rec_dir: Path) -> list[dict]:
    import torch
    files = sorted(Path(rec_dir).glob("sample_*.pt"))
    if not files:
        raise MimicError(f"No recorded samples in {rec_dir}.")
    return [torch.load(f, weights_only=True) for f in files]


def load_isolated_piece(split_dir: Path, rec_dir: Path):
    """Build only the recorded piece and fill it with its weights from the split files."""
    import torch
    from transformers import AutoConfig

    meta_path = Path(rec_dir) / "mimic.json"
    split_meta_path = Path(split_dir) / "metadata.json"
    if not meta_path.is_file():
        raise MimicError(f"{rec_dir} is not a recording folder (no mimic.json).")
    if not split_meta_path.is_file():
        raise MimicError(f"{split_dir} is not a split_model.py output folder (no metadata.json).")
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    split_meta = json.loads(split_meta_path.read_text(encoding="utf-8"))
    config = AutoConfig.from_pretrained(rec_dir)
    components = split_meta["components"]

    # Skeleton with no memory behind it, so big models cost nothing here.
    skeleton = build_skeleton(config, empty=True, class_name=meta["model_class"])
    piece_name = meta["piece"]
    run_dtype = getattr(torch, meta.get("dtype", "float32"), torch.float32)

    def read(comp):
        value = torch.from_numpy(np.load(Path(split_dir) / comp["file"]))
        if comp.get("storage") == "raw-bits":
            value = value.view(getattr(torch, comp["dtype"]))  # bits saved by --keep-dtype
        return value

    # Step 1: let transformers' own conversion rules load the piece. Model files
    # often store weights differently from how the model holds them in memory
    # (for example each expert separately on disk, all experts stacked in memory).
    # Only the files that end up inside this piece are read.
    used = load_with_transformers_rules(skeleton, piece_name, components, read)

    # Step 2: anything still empty is matched by name, including shared (tied)
    # weights stored under another name (GPT-2's lm_head is stored as wte).
    aliases: dict[int, list[str]] = {}
    for full, t in list(skeleton.named_parameters(remove_duplicate=False)) + list(skeleton.named_buffers(remove_duplicate=False)):
        aliases.setdefault(id(t), []).append(full)
    by_name = {}
    for comp in components:
        by_name.setdefault(strip_prefix(comp["original_name"]), comp)
        by_name.setdefault(comp["name"], comp)

    piece = skeleton.get_submodule(piece_name)
    missing, from_init, by_name_count = [], [], 0
    for mod_name, module in piece.named_modules():
        for store, is_buffer in ((module._parameters, False), (module._buffers, True)):
            for name, t in list(store.items()):
                if t is None or not t.is_meta:
                    continue
                local = f"{mod_name}.{name}" if mod_name else name
                own = f"{piece_name}.{local}"
                candidates = [own] + [a for a in aliases.get(id(t), []) if a != own]
                comp = next((by_name[strip_prefix(n)] for n in candidates if strip_prefix(n) in by_name), None)
                if comp is None:
                    (from_init if is_buffer else missing).append(local)
                    continue
                value = read(comp)
                if tuple(value.shape) != tuple(t.shape):
                    raise MimicError(f"{own}: split file has shape {tuple(value.shape)}, piece expects {tuple(t.shape)}.")
                store[name] = torch.nn.Parameter(value, requires_grad=False) if not is_buffer else value
                by_name_count += 1

    if missing:
        raise MimicError(
            f"These weights of {piece_name} are not in {split_dir}:\n  " + "\n  ".join(f"{piece_name}.{m}" for m in missing)
            + "\nWas the split made from the same model as the recording?"
        )
    if from_init:
        # Values like rotary frequencies are computed at startup, not stored in
        # the model file. Build a real copy of the model just to compute them.
        print(f"Computing {len(from_init)} startup values not stored in the model files: {', '.join(from_init)}")
        real = build_skeleton(config, empty=False, class_name=meta["model_class"])
        src = dict(real.get_submodule(piece_name).named_buffers())
        for local in from_init:
            mod_name, _, name = local.rpartition(".")
            piece.get_submodule(mod_name)._buffers[name] = src[local].clone()
        del real

    set_tensor_dtypes(piece, meta.get("tensor_dtypes", {}), run_dtype)
    piece.eval()
    print(f"Built {piece_name} alone from {used + by_name_count} weight files in {split_dir} ({str(run_dtype).replace('torch.', '')})")
    return piece, meta


def load_with_transformers_rules(skeleton, piece_name: str, components: list[dict], read) -> int:
    """Load the piece through transformers' checkpoint conversion rules. Returns how
    many split files were used. Returns 0 (and does nothing) if this version of
    transformers has no conversion rules, so name matching takes over."""
    try:
        from transformers.conversion_mapping import get_model_conversion_mapping
        from transformers.core_model_loading import (WeightConverter, WeightRenaming,
                                                     convert_and_load_state_dict_in_model, rename_source_key)
        from transformers.modeling_utils import LoadStateDictConfig
    except ImportError:
        return 0
    try:
        mapping = get_model_conversion_mapping(skeleton) or []
    except Exception:
        return 0
    renamings = [m for m in mapping if isinstance(m, WeightRenaming)]
    converters = [m for m in mapping if isinstance(m, WeightConverter)]
    meta_sd = skeleton.state_dict()
    wanted = {}
    for comp in components:
        try:
            target, _ = rename_source_key(comp["original_name"], renamings, converters,
                                          skeleton.base_model_prefix, meta_sd)
        except Exception:
            continue
        if target == piece_name or target.startswith(piece_name + "."):
            wanted[comp["original_name"]] = comp
    if not wanted:
        return 0
    state = {key: read(comp) for key, comp in wanted.items()}
    try:
        from transformers.utils import logging as hf_logging
        hf_logging.disable_progress_bar()
    except Exception:
        pass
    cfg = LoadStateDictConfig(download_kwargs={}, dtype_plan={}, weight_mapping=mapping)
    convert_and_load_state_dict_in_model(skeleton, state, cfg)
    return len(wanted)


def set_tensor_dtypes(piece, wanted: dict, default):
    """Give every weight and buffer the exact type it had in the real model."""
    import torch
    for mod_name, module in piece.named_modules():
        for store in (module._parameters, module._buffers):
            for name, t in list(store.items()):
                if t is None or not t.is_floating_point():
                    continue
                full = f"{mod_name}.{name}" if mod_name else name
                dt = getattr(torch, wanted.get(full, ""), None) or default
                if t.dtype != dt:
                    new = t.data.to(dt)
                    store[name] = torch.nn.Parameter(new, requires_grad=t.requires_grad) if isinstance(t, torch.nn.Parameter) else new


def build_skeleton(config, empty: bool, class_name: str | None = None):
    import torch
    import transformers

    config._attn_implementation = "eager"
    cls = getattr(transformers, class_name, None) if class_name else None
    if cls is None:
        archs = getattr(config, "architectures", None) or []
        cls = next((getattr(transformers, a) for a in archs if hasattr(transformers, a)), None)
    device = torch.device("meta") if empty else torch.device("cpu")
    with device:
        if cls is not None:
            return cls(config)
        from transformers import AutoModelForCausalLM
        return AutoModelForCausalLM.from_config(config, trust_remote_code=TRUST_REMOTE_CODE)


def tensors_in(obj) -> list:
    import torch
    if isinstance(obj, torch.Tensor):
        return [obj]
    if isinstance(obj, (tuple, list)):
        return [t for x in obj for t in tensors_in(x)]
    if isinstance(obj, dict):
        return [t for x in obj.values() for t in tensors_in(x)]
    return []


def strip_prefix(name: str) -> str:
    changed = True
    while changed:
        changed = False
        for prefix in STRIP_PREFIXES:
            if name.startswith(prefix) and len(name) > len(prefix):
                name = name[len(prefix):]
                changed = True
    return name


if __name__ == "__main__":
    sys.exit(main())
