#!/usr/bin/env python3
"""
Edit the weights of a split model (a folder made by split_model.py) and save
the result as a NEW split folder. The original folder is never changed.

Choose what to edit:
  --target PATTERN     pieces by name, * allowed: "layers.3.self_attn.q_proj.weight",
                       "layers.*.mlp.*". Repeatable.
  --layers 3 / 3-5 / 1,4,7   only these layers
  --category attention|feed_forward|embeddings|layer_norm|output|other
  --head 2 / 0-3       attention heads (needs --layers)
  --neuron 10 / 0-99   feed-forward neurons (needs --layers)
  --expert 5           only this expert in a mixture-of-experts model
  --part               which side of a head or neuron to edit:
                         heads:   out (default), q, k, v, all
                         neurons: out (default), in, all
                       "out" removes exactly that head's or neuron's
                       contribution, so zeroing it is a clean knockout.

Operations (--op):
  zero                 set to 0
  scale --value X      multiply by X (0.5 weakens, 2 strengthens)
  mean                 replace with the average of what was selected
  noise --value X      add random noise, X times the tensor's spread (--seed)
  copy --from DIR [--from-layer N]
                       copy the same piece (and same head/neuron slice) from
                       another split folder, or from layer N of this one
  remove-direction --direction FILE --direction-layer N [--value S]
                       strip a direction found by `mimic.py direction` out of
                       every weight that writes into the model's running total
                       (attention outputs, feed-forward outputs, experts,
                       embeddings and their biases), so the model can no longer
                       push its internal state that way. --value is the strength:
                       1 removes it fully (default), 0.5 halves it. With no
                       --target, every such weight is edited; --layers limits it.
  amplify-direction --direction FILE --direction-layer N --value X
                       the opposite: scale how much the model writes along the
                       direction by X. 2 doubles it, 1.5 is +50%, 1 changes
                       nothing, 0 is the same as remove-direction. Use it to push
                       a model toward a behavior you showed it with set A.

Undo:
  --undo N             rebuild an edited folder without its Nth edit (1 = first,
                       as listed in metadata.json). Every other edit is replayed
                       from the original split, in order, into a new folder.

Other:
  --preview            show what would change; write nothing
  -o OUT               output folder (default: <input>_edited)

Unchanged files are linked to the input folder, not copied, so editing one
piece of a huge model costs only that piece's size. Every edit is logged in
the output's metadata.json. Run it again on an edited folder to stack edits.

Examples:
  python edit_model.py llama_split --layers 5 --head 3 --op zero -o no_head3
  python edit_model.py llama_split --target "layers.*.mlp.down_proj.weight" --op scale --value 0.5
  python edit_model.py mixtral_split --layers 2 --expert 4 --target "*" --op zero
"""

from __future__ import annotations

import argparse
import fnmatch
import json
import os
import re
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

LAYER_RE = re.compile(r"(?:^|\.)(?:h|layers|layer|blocks|block|blk)\.(\d+)\.")
EXPERT_RE = re.compile(r"\.experts\.(\d+)\.")
CATEGORIES = ("embeddings", "attention", "feed_forward", "layer_norm", "output", "other")


class EditError(Exception):
    pass


# --------------------------------------------------------------------------
# command line
# --------------------------------------------------------------------------

def main() -> int:
    ap = argparse.ArgumentParser(description="Edit pieces of a split model and save a new split folder.",
                                 formatter_class=argparse.RawDescriptionHelpFormatter, epilog=__doc__)
    ap.add_argument("split_dir", help="Folder made by split_model.py (or by an earlier edit)")
    ap.add_argument("-o", "--output", help="Output folder. Default: <split_dir>_edited")
    ap.add_argument("--target", action="append", default=[], help="Piece name pattern, * allowed. Repeatable.")
    ap.add_argument("--layers", help="Layer numbers: 3, 3-5, 1,4,7")
    ap.add_argument("--category", choices=CATEGORIES)
    ap.add_argument("--head", help="Attention head numbers: 2, 0-3, 1,5")
    ap.add_argument("--neuron", help="Feed-forward neuron numbers: 10, 0-99")
    ap.add_argument("--expert", type=int, help="Only this expert (mixture-of-experts models)")
    ap.add_argument("--part", choices=["out", "q", "k", "v", "in", "all"], default="out")
    ap.add_argument("--op", choices=["zero", "scale", "mean", "noise", "copy", "remove-direction", "amplify-direction"])
    ap.add_argument("--undo", type=int, help="Rebuild without edit number N (see the edit log)")
    ap.add_argument("--direction", help="File made by mimic.py direction (remove-direction)")
    ap.add_argument("--direction-layer", type=int, help="Which of its directions to use; mimic.py suggests one")
    ap.add_argument("--value", type=float, help="Number for scale or noise")
    ap.add_argument("--seed", type=int, default=0, help="Seed for noise (default 0)")
    ap.add_argument("--from", dest="from_dir", help="Split folder to copy from (copy)")
    ap.add_argument("--from-layer", type=int, help="Copy from this layer instead of the same layer (copy)")
    ap.add_argument("--preview", action="store_true", help="Show what would change, write nothing")
    args = ap.parse_args()
    if not args.op and args.undo is None:
        ap.error("--op is required (or --undo N)")
    try:
        if args.undo is not None:
            return undo(args)
        return run(args)
    except EditError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


def run(args) -> int:
    src = Path(args.split_dir).resolve()
    meta = load_meta(src)
    comps = meta["components"]

    direction = None
    if args.op == "amplify-direction":
        if args.value is None:
            raise EditError("--op amplify-direction needs --value (2 doubles it, 1.5 is +50%).")
    if args.op in ("remove-direction", "amplify-direction"):
        direction = load_direction(args)
        if args.value is None:
            args.value = 1.0
    if args.op in ("scale", "noise") and args.value is None:
        raise EditError(f"--op {args.op} needs --value.")
    if args.op == "copy" and not args.from_dir and args.from_layer is None:
        raise EditError("--op copy needs --from <split folder> and/or --from-layer <n>.")
    if (args.head or args.neuron) and not args.layers:
        raise EditError("--head and --neuron need --layers, so it's clear which layer's heads or neurons you mean.")
    if args.head and args.neuron:
        raise EditError("Edit heads and neurons in separate runs.")
    if args.op not in ("remove-direction", "amplify-direction") and not (args.target or args.category or args.head or args.neuron or args.expert is not None):
        raise EditError("Say what to edit: --target, --category, --head, --neuron or --expert.")

    plan = build_plan(args, meta, comps, direction)
    if not plan:
        raise EditError("Nothing matched. Check names with the files in the split folder.")

    print(f"Input: {src}")
    print(f"Operation: {describe_op(args)}")
    print(f"{len(plan)} tensor(s) will change:")
    for item in plan:
        print(f"  {item['comp']['name']}  {tuple(item['comp']['shape'])}  -> {item['what']}")
    for note in sorted({i['note'] for i in plan if i.get('note')}):
        print(f"Note: {note}")
    if args.preview:
        print("Preview only: nothing was written.")
        return 0

    out = Path(args.output or f"{src}_edited").resolve()
    if out == src:
        raise EditError("Output folder must be different from the input folder.")
    if out.exists() and any(out.iterdir()):
        raise EditError(f"{out} already exists and is not empty. Pick another -o.")

    source_for_copy = load_source(args, src, meta)
    changed: dict[str, np.ndarray] = {}
    log_targets = []
    last_use = {it["comp"]["file"]: n for n, it in enumerate(plan)}  # a piece can be edited by several items
    for n, item in enumerate(plan):
        comp = item["comp"]
        arr = changed.get(comp["file"])
        if arr is None:
            arr = read_float(src, comp)
        if args.op == "remove-direction":
            arr = remove_direction(arr, item["axis"], direction, args.value)
        elif args.op == "amplify-direction":
            arr = remove_direction(arr, item["axis"], direction, 1.0 - args.value)  # keep X times the component
        else:
            arr = apply_op(arr, item["slices"], args, comp, source_for_copy)
        # once a piece's last edit is done, keep it in its saved form (smaller than float32)
        changed[comp["file"]] = encode_like_original(arr, comp) if last_use[comp["file"]] == n else arr
        log_targets.append({"name": comp["name"], "file": comp["file"], "slice": item["what"]})

    # Write the new folder: changed files fresh, everything else linked.
    linked = copied = 0
    for comp in comps:
        dest = out / comp["file"]
        dest.parent.mkdir(parents=True, exist_ok=True)
        if comp["file"] in changed:
            save_encoded(dest, changed[comp["file"]])
        else:
            try:
                os.link(src / comp["file"], dest)
                linked += 1
            except OSError:
                shutil.copy2(src / comp["file"], dest)
                copied += 1
    for name in CATEGORIES:
        (out / name).mkdir(parents=True, exist_ok=True)
    if (src / "model_files").is_dir():  # config and word list travel with the model
        (out / "model_files").mkdir(exist_ok=True)
        for f in (src / "model_files").iterdir():
            if f.is_file():
                try:
                    os.link(f, out / "model_files" / f.name)
                except OSError:
                    shutil.copy2(f, out / "model_files" / f.name)

    new_meta = dict(meta)
    new_meta["edited_from"] = str(src)
    new_meta["root_split"] = meta.get("root_split") or str(src)  # the unedited split this chain started from
    new_meta["edits"] = list(meta.get("edits", [])) + [{
        "when": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "operation": args.op,
        "input_folder": str(src),
        "value": args.value,
        "seed": args.seed if args.op == "noise" else None,
        "copied_from": str(Path(args.from_dir).resolve()) if args.from_dir else None,
        "from_layer": args.from_layer,
        "direction_file": str(Path(args.direction).resolve()) if args.direction else None,
        "direction_layer": args.direction_layer,
        "selection": {k: getattr(args, k) for k in ("target", "layers", "category", "head", "neuron", "expert", "part")},
        "changed": log_targets,
    }]
    (out / "metadata.json").write_text(json.dumps(new_meta, indent=2), encoding="utf-8")
    print(f"Saved edited model to {out}")
    print(f"  {len(changed)} file(s) rewritten, {linked} linked to the original" + (f", {copied} copied" if copied else ""))
    print(f"  Edit log: {len(new_meta['edits'])} edit(s) in metadata.json")
    return 0


def undo(args) -> int:
    """Rebuild the folder from its original split, replaying every edit except number N."""
    import tempfile
    src = Path(args.split_dir).resolve()
    meta = load_meta(src)
    edits = meta.get("edits", [])
    if not edits:
        raise EditError(f"{src} has no edits to undo.")
    if not 1 <= args.undo <= len(edits):
        raise EditError(f"{src} has edits 1-{len(edits)}; there is no edit {args.undo}.")
    root = meta.get("root_split") or (edits[0].get("input_folder") if edits else None)
    if not root or not (Path(root) / "metadata.json").is_file():
        raise EditError("This folder's log doesn't say which original split it started from (it was edited before "
                        "undo existed, or the original was moved), so the edit can't be undone.")
    out = Path(args.output or f"{src}_undo{args.undo}").resolve()
    if out.exists() and any(out.iterdir()):
        raise EditError(f"{out} already exists and is not empty. Pick another -o.")
    keep = [e for i, e in enumerate(edits, 1) if i != args.undo]
    print(f"Undoing edit {args.undo} ({edits[args.undo - 1]['operation']}); replaying {len(keep)} other edit(s) "
          f"from {root}")
    work = Path(tempfile.mkdtemp(prefix="undo_", dir=str(out.parent)))
    try:
        current = Path(root)
        for n, e in enumerate(keep, 1):
            step_out = out if n == len(keep) else work / f"step{n}"
            sel = e.get("selection", {})
            replay = argparse.Namespace(
                split_dir=str(current), output=str(step_out), op=e["operation"], value=e.get("value"),
                seed=e.get("seed") if e.get("seed") is not None else 0, from_dir=e.get("copied_from"),
                from_layer=e.get("from_layer"), direction=e.get("direction_file"),
                direction_layer=e.get("direction_layer"), preview=False, undo=None,
                target=sel.get("target") or [], layers=sel.get("layers"), category=sel.get("category"),
                head=sel.get("head"), neuron=sel.get("neuron"), expert=sel.get("expert"), part=sel.get("part") or "out")
            print(f"  replaying edit: {describe_op(replay)}")
            import contextlib, io
            with contextlib.redirect_stdout(io.StringIO()):
                run(replay)
            current = step_out
        if not keep:  # undoing the only edit: the result is the original split, linked
            link_copy(Path(root), out)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    print(f"Saved to {out} ({len(keep)} edit(s) kept)")
    return 0


def link_copy(src: Path, out: Path) -> None:
    for name in CATEGORIES:
        (out / name).mkdir(parents=True, exist_ok=True)
    for f in src.rglob("*"):
        if f.is_file():
            dest = out / f.relative_to(src)
            dest.parent.mkdir(parents=True, exist_ok=True)
            if f.name == "metadata.json":
                shutil.copy2(f, dest)
                continue
            try:
                os.link(f, dest)
            except OSError:
                shutil.copy2(f, dest)


def describe_op(args) -> str:
    if args.op == "scale":
        return f"scale x{args.value}"
    if args.op == "noise":
        return f"noise {args.value} x spread, seed {args.seed}"
    if args.op == "amplify-direction":
        return f"amplify direction {args.direction_layer} from {args.direction} x{args.value}"
    if args.op == "remove-direction":
        return f"remove direction {args.direction_layer} from {args.direction}, strength {args.value}"
    if args.op == "copy":
        where = args.from_dir or "this model"
        return f"copy from {where}" + (f", layer {args.from_layer}" if args.from_layer is not None else "")
    return args.op


# --------------------------------------------------------------------------
# choosing what to edit
# --------------------------------------------------------------------------

def parse_numbers(text: str | None) -> list[int] | None:
    if not text:
        return None
    nums: list[int] = []
    for part in text.replace(" ", "").split(","):
        if "-" in part:
            a, b = part.split("-", 1)
            nums.extend(range(int(a), int(b) + 1))
        elif part:
            nums.append(int(part))
    return sorted(set(nums))


def layer_of(name: str) -> int | None:
    m = LAYER_RE.search(name)
    return int(m.group(1)) if m else None


def build_plan(args, meta: dict, comps: list[dict], direction=None) -> list[dict]:
    layers = parse_numbers(args.layers)
    heads = parse_numbers(args.head)
    neurons = parse_numbers(args.neuron)

    def selected(c) -> bool:
        n = c["name"]
        if layers is not None and layer_of(n) not in layers:
            return False
        if args.category and c["category"] != args.category:
            return False
        if args.expert is not None:
            m = EXPERT_RE.search("." + n)
            if not m or int(m.group(1)) != args.expert:
                return False
        if args.target and not any(fnmatch.fnmatchcase(n, t) or fnmatch.fnmatchcase(c["original_name"], t)
                                    for t in args.target):
            return False
        return True

    pool = [c for c in comps if selected(c)]
    if args.op in ("remove-direction", "amplify-direction"):
        if heads or neurons:
            raise EditError("remove-direction works on whole weights; leave out --head and --neuron.")
        return plan_direction(pool, direction, meta, layers is not None, Path(args.split_dir).resolve())
    if heads:
        return plan_heads(pool, heads, args.part, meta)
    if neurons:
        return plan_neurons(pool, neurons, args.part)
    if args.part != "out":
        raise EditError("--part only applies with --head or --neuron.")
    return [{"comp": c, "slices": None, "what": "whole tensor"} for c in pool]


# Each rule: name ending -> (role, axis that holds the heads/neurons, how it's laid out)
HEAD_RULES = [
    # Llama-style: Llama, Qwen, Mistral, Mixtral, DeepSeek-style dense attention, Gemma, Phi-3...
    ("self_attn.q_proj.weight", "q", 0, "plain"), ("self_attn.q_proj.bias", "q", 0, "plain"),
    ("self_attn.k_proj.weight", "k", 0, "kv"), ("self_attn.k_proj.bias", "k", 0, "kv"),
    ("self_attn.v_proj.weight", "v", 0, "kv"), ("self_attn.v_proj.bias", "v", 0, "kv"),
    ("self_attn.o_proj.weight", "out", 1, "plain"),
    # GPT-2 (Conv1D: weights are stored input x output)
    ("attn.c_attn.weight", "qkv", 1, "gpt2"), ("attn.c_attn.bias", "qkv", 0, "gpt2"),
    ("attn.c_proj.weight", "out", 0, "plain"),
    # GPT-NeoX / Pythia (q, k, v interleaved per head)
    ("attention.query_key_value.weight", "qkv", 0, "neox"), ("attention.query_key_value.bias", "qkv", 0, "neox"),
    ("attention.dense.weight", "out", 1, "plain"),
]

NEURON_RULES = [
    # name ending -> (role, axis)
    ("gate_proj.weight", "in", 0), ("up_proj.weight", "in", 0), ("down_proj.weight", "out", 1),
    ("gate_proj.bias", "in", 0), ("up_proj.bias", "in", 0),
    (".w1.weight", "in", 0), (".w3.weight", "in", 0), (".w2.weight", "out", 1),      # Mixtral experts
    ("mlp.c_fc.weight", "in", 1), ("mlp.c_fc.bias", "in", 0), ("mlp.c_proj.weight", "out", 0),  # GPT-2
    ("dense_h_to_4h.weight", "in", 0), ("dense_h_to_4h.bias", "in", 0), ("dense_4h_to_h.weight", "out", 1),  # NeoX
    ("mlp.fc1.weight", "in", 0), ("mlp.fc1.bias", "in", 0), ("mlp.fc2.weight", "out", 1),
]


def plan_heads(pool: list[dict], heads: list[int], part: str, meta: dict) -> list[dict]:
    n_heads = meta.get("num_heads")
    if not n_heads:
        raise EditError("metadata.json has no head count (num_heads), so heads can't be located.")
    parts = {"q", "k", "v", "out"} if part == "all" else {part}
    if part == "in":
        raise EditError("For heads, --part is out, q, k, v or all.")
    by_layer: dict[int, list[dict]] = {}
    for c in pool:
        by_layer.setdefault(layer_of(c["name"]), []).append(c)

    plan = []
    for layer, comps in sorted(by_layer.items(), key=lambda kv: (kv[0] is None, kv[0])):
        found_any = False
        q_rows = next((c["shape"][0] for c in comps if c["name"].endswith("self_attn.q_proj.weight")), None)
        for c in comps:
            rule = next((r for r in HEAD_RULES if c["name"].endswith(r[0])), None)
            if rule is None:
                continue
            found_any = True
            _, role, axis, layout = rule
            size = c["shape"][axis]
            if layout == "gpt2":
                hd = size // 3 // n_heads
                roles = [r for r in ("q", "k", "v") if r in parts]
                slices = [(axis, slice(off * n_heads * hd + h * hd, off * n_heads * hd + (h + 1) * hd))
                          for h in heads for off, r in enumerate(("q", "k", "v")) if r in roles]
                check_heads(heads, n_heads, c)
                if slices:
                    plan.append(item(c, slices, f"heads {fmt(heads)} ({','.join(roles)}) on axis {axis}"))
                continue
            if layout == "neox":
                hd = size // 3 // n_heads
                inner = [i for i, r in enumerate(("q", "k", "v")) if r in parts]
                slices = [(axis, slice(h * 3 * hd + i * hd, h * 3 * hd + (i + 1) * hd)) for h in heads for i in inner]
                check_heads(heads, n_heads, c)
                if slices:
                    plan.append(item(c, slices, f"heads {fmt(heads)} ({','.join('qkv'[i] for i in inner)}) on axis {axis}"))
                continue
            if role not in parts:
                continue
            if layout == "kv":
                # Grouped-query attention: several query heads share one key/value head.
                hd = (q_rows // n_heads) if q_rows else size // n_heads
                n_kv = size // hd
                group = n_heads // n_kv
                kv_heads = sorted({h // group for h in heads})
                slices = [(axis, slice(k * hd, (k + 1) * hd)) for k in kv_heads]
                note = (f"{role}: this model shares each key/value head between {group} query heads, "
                        f"so editing it affects query heads {fmt([h for k in kv_heads for h in range(k * group, (k + 1) * group)])}"
                        if group > 1 else None)
                plan.append(item(c, slices, f"key/value heads {fmt(kv_heads)} on axis {axis}", note))
                continue
            hd = size // n_heads
            check_heads(heads, n_heads, c)
            slices = [(axis, slice(h * hd, (h + 1) * hd)) for h in heads]
            plan.append(item(c, slices, f"heads {fmt(heads)} ({role}) on axis {axis}"))
        if not found_any:
            names = ", ".join(c["name"] for c in comps[:6])
            raise EditError(f"I don't know where the attention heads are in layer {layer} of this model family "
                            f"(saw: {names}...). Head editing supports Llama-style, GPT-2 and GPT-NeoX layouts. "
                            "Edit whole tensors with --target instead.")
    return plan


def plan_neurons(pool: list[dict], neurons: list[int], part: str) -> list[dict]:
    if part in ("q", "k", "v"):
        raise EditError("For neurons, --part is out, in or all.")
    parts = {"in", "out"} if part == "all" else {part}
    plan = []
    for c in pool:
        rule = next((r for r in NEURON_RULES if c["name"].endswith(r[0])), None)
        if rule is None or rule[1] not in parts:
            continue
        _, role, axis = rule
        if neurons[-1] >= c["shape"][axis]:
            raise EditError(f"{c['name']} has {c['shape'][axis]} neurons; asked for up to {neurons[-1]}.")
        plan.append(item(c, [(axis, n) for n in neurons], f"neurons {fmt(neurons)} ({role}) on axis {axis}"))
    if not plan and pool:
        raise EditError("Found no feed-forward weights I know how to slice in that selection. "
                        "Neuron editing supports Llama-style, Mixtral experts, GPT-2 and GPT-NeoX layouts.")
    return plan


# Weights that write into the running total (the "residual stream"), and which axis is their output.
# name ending -> output axis (None = a bias vector)
WRITER_RULES = [
    ("self_attn.o_proj.weight", 0), ("self_attn.o_proj.bias", None),
    ("down_proj.weight", 0), ("down_proj.bias", None),            # Llama/Qwen/Mistral MLPs and MoE experts
    (".w2.weight", 0),                                            # Mixtral experts
    ("attn.c_proj.weight", 1), ("attn.c_proj.bias", None),        # GPT-2 (stored input x output)
    ("mlp.c_proj.weight", 1), ("mlp.c_proj.bias", None),
    ("attention.dense.weight", 0), ("attention.dense.bias", None),  # GPT-NeoX
    ("dense_4h_to_h.weight", 0), ("dense_4h_to_h.bias", None),
    ("mlp.fc2.weight", 0), ("mlp.fc2.bias", None),
]
# Families that normalize a block's output before adding it to the running total; the norm can
# re-introduce some of the direction, so removal is close but not exact there.
POST_NORM_FAMILIES = ("gemma2", "gemma3", "gemma3_text", "olmo2", "cohere2")


def plan_direction(pool: list[dict], direction: np.ndarray, meta: dict, layers_given: bool, src: Path | None = None) -> list[dict]:
    width = direction.shape[0]
    plan = []
    for c in pool:
        rule = next((r for r in WRITER_RULES if c["name"].endswith(r[0])), None)
        if rule is not None:
            axis = rule[1]
            size = c["shape"][0] if axis is None else c["shape"][axis]
            if size != width:
                raise EditError(f"{c['name']}: output size {size} doesn't match the direction's width {width}. "
                                "Was the direction found on this model?")
            plan.append({"comp": c, "slices": None, "axis": axis, "what": "direction removed" + (" (bias)" if axis is None else "")})
        elif c["category"] == "embeddings" and not layers_given and len(c["shape"]) == 2 and c["shape"][1] == width:
            plan.append({"comp": c, "slices": None, "axis": 1, "what": "direction removed (embedding)"})
            # Tied models (Qwen3, Gemma...) can still store the output head as a second, identical copy
            # of the embedding. Edit that copy the same way so the two stay identical and tied.
            head = tied_output_copy(c, meta, src)
            if head is not None and all(p["comp"] is not head for p in plan):
                plan.append({"comp": head, "slices": None, "axis": 1,
                             "what": "direction removed (output head, kept identical to the tied embedding)"})
    if not plan:
        raise EditError("Found no weights that write into the running total in that selection. Supported: Llama-style "
                        "(incl. Qwen, Mistral, DeepSeek-style experts), Mixtral, GPT-2 and GPT-NeoX layouts.")
    if str(meta.get("model_type", "")).lower() in POST_NORM_FAMILIES:
        plan[0]["note"] = (f"{meta['model_type']} normalizes each block's output before adding it, which can put back a "
                           "little of the direction; the removal will be strong but not exact.")
    return plan


def tied_output_copy(emb: dict, meta: dict, src: Path | None):
    """The output head, if the split stores it as an exact copy of this embedding (a tied model)."""
    if src is None:
        return None
    for c in meta["components"]:
        if c["category"] == "output" and c["shape"] == emb["shape"] and c.get("dtype") == emb.get("dtype"):
            if np.array_equal(np.load(src / c["file"]), np.load(src / emb["file"])):
                return c
    return None


def load_direction(args) -> np.ndarray:
    if not args.direction:
        raise EditError("--op remove-direction needs --direction <file from mimic.py direction>.")
    try:
        data = np.load(args.direction)
        directions = data["directions"]
    except Exception as exc:
        raise EditError(f"Could not read {args.direction}: {exc}")
    if args.direction_layer is None:
        args.direction_layer = int(data["best"])
        print(f"No --direction-layer given; using the suggested one: {args.direction_layer}")
    if not 0 <= args.direction_layer < directions.shape[0]:
        raise EditError(f"{args.direction} has directions 0-{directions.shape[0] - 1}; asked for {args.direction_layer}.")
    d = directions[args.direction_layer].astype(np.float64)
    return d / max(np.linalg.norm(d), 1e-12)


def remove_direction(arr: np.ndarray, axis, d: np.ndarray, strength: float) -> np.ndarray:
    """Take the direction out of what this weight can write: W <- W - s * d (d . W)."""
    if axis is None:                       # bias vector
        w = arr.astype(np.float64)
        return (w - strength * np.dot(w, d) * d).astype(arr.dtype)
    out = np.empty_like(arr)
    step = 8192                            # blocks keep big weights (embeddings) from needing several full float64 copies
    if axis == 0:                          # output along rows: W is [width x inputs]; columns are independent
        for j in range(0, arr.shape[1], step):
            w = arr[:, j:j + step].astype(np.float64)
            out[:, j:j + step] = w - strength * np.outer(d, d @ w)
    else:                                  # output along columns: W is [inputs x width]; rows are independent
        for i in range(0, arr.shape[0], step):
            w = arr[i:i + step].astype(np.float64)
            out[i:i + step] = w - strength * np.outer(w @ d, d)
    return out


def check_heads(heads, n_heads, c):
    if heads[-1] >= n_heads:
        raise EditError(f"This model has {n_heads} heads (0-{n_heads - 1}); asked for head {heads[-1]} in {c['name']}.")


def item(c, slices, what, note=None) -> dict:
    return {"comp": c, "slices": slices, "what": what, "note": note}


def fmt(nums: list[int]) -> str:
    if len(nums) > 1 and nums == list(range(nums[0], nums[-1] + 1)):
        return f"{nums[0]}-{nums[-1]}"
    return ",".join(str(n) for n in nums)


# --------------------------------------------------------------------------
# applying the edit
# --------------------------------------------------------------------------

def index_for(arr: np.ndarray, axis: int, sl):
    idx = [slice(None)] * arr.ndim
    idx[axis] = sl
    return tuple(idx)


def apply_op(arr: np.ndarray, slices, args, comp: dict, source) -> np.ndarray:
    arr = arr.copy()
    regions = [tuple(slice(None) for _ in range(arr.ndim))] if slices is None else [index_for(arr, a, s) for a, s in slices]
    if args.op == "zero":
        for r in regions:
            arr[r] = 0
    elif args.op == "scale":
        for r in regions:
            arr[r] = arr[r] * args.value
    elif args.op == "mean":
        values = np.concatenate([np.asarray(arr[r], dtype=np.float64).ravel() for r in regions])
        m = values.mean() if values.size else 0.0
        for r in regions:
            arr[r] = m
    elif args.op == "noise":
        rng = np.random.default_rng(args.seed)
        spread = float(np.std(arr)) if arr.size else 0.0
        for r in regions:
            arr[r] = arr[r] + rng.normal(0.0, args.value * spread, np.shape(arr[r])).astype(arr.dtype)
    elif args.op == "copy":
        other = source(comp)
        if other.shape != arr.shape:
            raise EditError(f"Can't copy into {comp['name']}: source shape {other.shape}, target shape {arr.shape}.")
        for r in regions:
            arr[r] = other[r]
    return arr


def load_source(args, src: Path, meta: dict):
    """Returns a function giving the tensor to copy from for a target piece."""
    if args.op != "copy":
        return None
    from_dir = Path(args.from_dir).resolve() if args.from_dir else src
    from_meta = load_meta(from_dir) if from_dir != src else meta
    by_name = {c["name"]: c for c in from_meta["components"]}

    def source(comp: dict) -> np.ndarray:
        name = comp["name"]
        if args.from_layer is not None:
            m = LAYER_RE.search(name)
            if not m:
                raise EditError(f"{name} isn't inside a numbered layer, so --from-layer doesn't apply.")
            a, b = m.span(1)
            name = name[:a] + str(args.from_layer) + name[b:]
        other = by_name.get(name)
        if other is None:
            raise EditError(f"{name} is not in {from_dir}.")
        return read_float(from_dir, other)
    return source


# --------------------------------------------------------------------------
# reading and writing in the original number type
# --------------------------------------------------------------------------

def load_meta(folder: Path) -> dict:
    p = folder / "metadata.json"
    if not p.is_file():
        raise EditError(f"{folder} is not a split folder (no metadata.json). Make one with split_model.py.")
    return json.loads(p.read_text(encoding="utf-8"))


def read_float(folder: Path, comp: dict) -> np.ndarray:
    """Load a piece as real numbers, whatever way it was stored."""
    arr = np.load(folder / comp["file"])
    if comp.get("storage") != "raw-bits":
        return arr
    if comp["dtype"] == "bfloat16":
        return (arr.astype(np.uint32) << 16).view(np.float32)
    return fp8_to_float(arr, comp["dtype"])


def encode_like_original(values: np.ndarray, comp: dict) -> np.ndarray:
    """The array exactly as write_like_original would save it."""
    if comp.get("storage") == "raw-bits":
        if comp["dtype"] == "bfloat16":
            flat = values.reshape(-1)
            out = np.empty(flat.shape, dtype=np.uint16)
            for i in range(0, flat.size, 1 << 24):  # in blocks: the rounding uses 64-bit temporaries
                out[i:i + (1 << 24)] = float_to_bf16_bits(flat[i:i + (1 << 24)].astype(np.float32))
            return out.reshape(values.shape)
        return float_to_fp8_bits(values.astype(np.float32), comp["dtype"])
    return values


def save_encoded(dest: Path, out: np.ndarray) -> None:
    if dest.exists() or dest.is_symlink():
        dest.unlink()  # never write through a link into the original file
    np.save(dest, np.ascontiguousarray(out), allow_pickle=False)


def write_like_original(dest: Path, values: np.ndarray, comp: dict) -> None:
    """Save in the same form the input used (raw bits stay raw bits)."""
    if dest.exists() or dest.is_symlink():
        dest.unlink()  # never write through a link into the original file
    if comp.get("storage") == "raw-bits":
        if comp["dtype"] == "bfloat16":
            out = float_to_bf16_bits(values.astype(np.float32))
        else:
            out = float_to_fp8_bits(values.astype(np.float32), comp["dtype"])
    else:
        out = values  # same type it was read in
    np.save(dest, np.ascontiguousarray(out), allow_pickle=False)


def float_to_bf16_bits(x: np.ndarray) -> np.ndarray:
    """Round float32 to the nearest bfloat16 (ties to even), as PyTorch does."""
    bits = x.view(np.uint32).astype(np.uint64)
    rounded = (bits + 0x7FFF + ((bits >> 16) & 1)) >> 16
    out = rounded.astype(np.uint16)
    nan = np.isnan(x)
    out[nan] = ((x.view(np.uint32)[nan] >> 16) | 0x40).astype(np.uint16)  # keep NaN a NaN
    return out


def fp8_to_float(bits: np.ndarray, dtype: str) -> np.ndarray:
    torch = _torch_or_fail(dtype)
    return torch.from_numpy(bits).view(getattr(torch, dtype)).float().numpy()


def float_to_fp8_bits(x: np.ndarray, dtype: str) -> np.ndarray:
    torch = _torch_or_fail(dtype)
    return torch.from_numpy(x).to(getattr(torch, dtype)).view(torch.uint8).numpy()


def _torch_or_fail(dtype: str):
    try:
        import torch
        return torch
    except ImportError:
        raise EditError(f"Editing {dtype} pieces kept as raw bits needs the torch package.")


if __name__ == "__main__":
    sys.exit(main())
