#!/usr/bin/env python3
"""
Build a new model out of the layers of other models (a "mutant"), from a recipe.
Writes a split folder; rejoin_model.py turns it into a runnable model.

Recipe (plain text, # starts a comment, paths are relative to the recipe file):

    A = llama_a_split            # name the parent split folders
    B = llama_b_split
    C = llama_base_split
    base = A                     # embeddings, final norm and output head come from here

    copy  A 0-15                 # each line adds layers, in order, to the new model
    copy  B 10-31                # stacking: layers may come from anywhere, repeat, overlap
    blend 20 A 0.5 B 0.5         # one layer: weighted average of layer 20 of A and B
    blend 21-23 A 0.7 B 0.3      # a range: one new layer per source layer
    task  24-31 A + 1.0 * (B - C)  # A plus B's difference from C (transplants B's "skill")

The new model's layers are numbered 0, 1, 2... in the order the lines produce them,
and the layer count in its config is updated. Per-layer lists in the config (such
as layer_types) follow their layers.

Before writing anything it checks that every parent has the same width, head
layout, vocabulary and layer layout. Parents that differ need a translator, which
this tool does not do.

Usage:
  python assemble_model.py recipe.txt -o mutant_split
  python assemble_model.py recipe.txt --preview
  python rejoin_model.py mutant_split -o mutant_model

Parents are never changed. Layers copied unchanged are linked, not copied.
Needs edit_model.py next to this file (for reading and writing bfloat16/fp8 pieces).
"""

from __future__ import annotations

import argparse
import copy as copy_mod
import hashlib
import json
import os
import re
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
try:
    from edit_model import read_float, write_like_original
except ImportError:
    print("ERROR: assemble_model.py needs edit_model.py in the same folder.", file=sys.stderr)
    sys.exit(1)

LAYER_RE = re.compile(r"((?:^|\.)(?:h|layers|layer|blocks|block)\.)(\d+)(\.)")
CATEGORIES = ("embeddings", "attention", "feed_forward", "layer_norm", "output", "other")
LAYER_COUNT_KEYS = ("num_hidden_layers", "n_layer", "num_layers", "n_layers")


class AssembleError(Exception):
    pass


def main() -> int:
    ap = argparse.ArgumentParser(description="Build a new model from layers of other models, from a recipe.",
                                 formatter_class=argparse.RawDescriptionHelpFormatter, epilog=__doc__)
    ap.add_argument("recipe", help="Recipe file")
    ap.add_argument("-o", "--output", help="Output split folder. Default: <recipe name>_split")
    ap.add_argument("--preview", action="store_true", help="Check the recipe and show the new model's layers; write nothing")
    ap.add_argument("--allow-different-vocab", action="store_true",
                    help="Allow parents whose word lists differ (only if you know they are compatible)")
    args = ap.parse_args()
    try:
        return run(args)
    except AssembleError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


# --------------------------------------------------------------------------
# the recipe
# --------------------------------------------------------------------------

def parse_recipe(path: Path) -> dict:
    if not path.is_file():
        raise AssembleError(f"No recipe at {path}.")
    models, base, steps = {}, None, []
    for n, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        where = f"recipe line {n} ({line!r})"
        m = re.fullmatch(r"(\w+)\s*=\s*(.+)", line)
        if m:
            key, value = m.group(1), m.group(2).strip()
            if key == "base":
                base = value
            else:
                folder = Path(value)
                models[key] = folder if folder.is_absolute() else (path.parent / folder)
            continue
        parts = line.split()
        op = parts[0].lower()
        if op == "copy":
            if len(parts) != 3:
                raise AssembleError(f"{where}: write it as  copy <model> <layers>")
            steps.append({"op": "copy", "model": parts[1], "layers": parse_range(parts[2], where), "line": line})
        elif op == "blend":
            if len(parts) < 4 or (len(parts) - 2) % 2:
                raise AssembleError(f"{where}: write it as  blend <layers> <model> <weight> <model> <weight> ...")
            pairs = [(parts[i], to_float(parts[i + 1], where)) for i in range(2, len(parts), 2)]
            steps.append({"op": "blend", "layers": parse_range(parts[1], where), "pairs": pairs, "line": line})
        elif op == "task":
            m = re.fullmatch(r"task\s+(\S+)\s+(\w+)\s*\+\s*([-+]?[\d.]+)\s*\*\s*\(\s*(\w+)\s*-\s*(\w+)\s*\)", line, re.I)
            if not m:
                raise AssembleError(f"{where}: write it as  task <layers> A + 1.0 * (B - C)")
            steps.append({"op": "task", "layers": parse_range(m.group(1), where), "a": m.group(2),
                          "scale": to_float(m.group(3), where), "b": m.group(4), "c": m.group(5), "line": line})
        else:
            raise AssembleError(f"{where}: unknown step '{parts[0]}'. Use copy, blend or task.")
    if not models:
        raise AssembleError("The recipe names no models. Start it with lines like:  A = path/to/split")
    if not steps:
        raise AssembleError("The recipe has no copy, blend or task lines, so the new model would have no layers.")
    base = base or next(iter(models))
    if base not in models:
        raise AssembleError(f"base = {base}, but no model is named {base}.")
    for s in steps:
        for name in step_models(s):
            if name not in models:
                raise AssembleError(f"'{s['line']}' uses model {name}, which the recipe doesn't name.")
    return {"models": models, "base": base, "steps": steps}


def step_models(step: dict) -> list[str]:
    if step["op"] == "copy":
        return [step["model"]]
    if step["op"] == "blend":
        return [m for m, _ in step["pairs"]]
    return [step["a"], step["b"], step["c"]]


def parse_range(text: str, where: str) -> list[int]:
    try:
        if "-" in text:
            a, b = (int(x) for x in text.split("-", 1))
            if b < a:
                raise ValueError
            return list(range(a, b + 1))
        return [int(text)]
    except ValueError:
        raise AssembleError(f"{where}: '{text}' is not a layer number or range like 3 or 0-15.")


def to_float(text: str, where: str) -> float:
    try:
        return float(text)
    except ValueError:
        raise AssembleError(f"{where}: '{text}' is not a number.")


# --------------------------------------------------------------------------
# reading the parents
# --------------------------------------------------------------------------

class Parent:
    def __init__(self, name: str, folder: Path):
        self.name, self.folder = name, folder.resolve()
        meta_path = self.folder / "metadata.json"
        if not meta_path.is_file():
            raise AssembleError(f"{name} = {folder}: not a split folder (no metadata.json).")
        self.meta = json.loads(meta_path.read_text(encoding="utf-8"))
        self.layers: dict[int, dict[str, dict]] = {}   # layer -> template name -> component
        self.other: list[dict] = []                    # not inside a numbered layer
        for c in self.meta["components"]:
            m = LAYER_RE.search(c["original_name"])
            if m:
                key = c["original_name"][:m.start(2)] + "{L}" + c["original_name"][m.end(2):]
                self.layers.setdefault(int(m.group(2)), {})[key] = c
            else:
                self.other.append(c)
        self.n_layers = max(self.layers) + 1 if self.layers else 0

    def layer(self, i: int, line: str) -> dict[str, dict]:
        if i not in self.layers:
            raise AssembleError(f"'{line}': {self.name} has layers 0-{self.n_layers - 1}, not {i}.")
        return self.layers[i]


def vocab_fingerprint(folder: Path) -> str | None:
    files = folder / "model_files"
    for name in ("tokenizer.json", "vocab.json", "tokenizer.model", "vocab.txt"):
        p = files / name
        if p.is_file():
            data = p.read_bytes()
            if name == "tokenizer.json":
                try:  # compare the word list itself, not formatting or unrelated settings
                    data = json.dumps(json.loads(data).get("model", {}).get("vocab"), sort_keys=True).encode()
                except Exception:
                    pass
            return hashlib.sha256(data).hexdigest()
    return None


def check_compatible(parents: dict[str, Parent], allow_vocab: bool) -> None:
    names = list(parents)
    first = parents[names[0]]
    for key in ("model_type", "hidden_size", "num_heads", "vocab_size"):
        values = {n: p.meta.get(key) for n, p in parents.items()}
        if len({json.dumps(v) for v in values.values()}) > 1:
            raise AssembleError(f"The parents differ in {key}: " + ", ".join(f"{n}={v}" for n, v in values.items())
                                + ". Their layers can't be combined directly; that needs a translator.")
    shapes = {n: {k: tuple(c["shape"]) for k, c in p.layers.get(0, {}).items()} for n, p in parents.items()}
    ref = shapes[names[0]]
    for n in names[1:]:
        if shapes[n] != ref:
            diff = sorted(set(ref.items()) ^ set(shapes[n].items()))[:4]
            raise AssembleError(f"{names[0]} and {n} have different layer layouts (first differences: {diff}). "
                                "They are not the same kind of model.")
    if not allow_vocab:
        prints = {n: vocab_fingerprint(p.folder) for n, p in parents.items()}
        if None not in prints.values() and len(set(prints.values())) > 1:
            raise AssembleError("The parents use different word lists (tokenizers). Mixing them makes the model read "
                                "words wrong. Use --allow-different-vocab only if you know they are the same list.")


# --------------------------------------------------------------------------
# building
# --------------------------------------------------------------------------

def run(args) -> int:
    recipe_path = Path(args.recipe).resolve()
    recipe = parse_recipe(recipe_path)
    used = {recipe["base"]} | {m for s in recipe["steps"] for m in step_models(s)}
    parents = {n: Parent(n, recipe["models"][n]) for n in recipe["models"] if n in used}
    check_compatible(parents, args.allow_different_vocab)
    base = parents[recipe["base"]]

    # Expand the recipe into one entry per new layer.
    new_layers = []
    for s in recipe["steps"]:
        for src in s["layers"]:
            for name in step_models(s):
                parents[name].layer(src, s["line"])
            new_layers.append({"step": s, "src": src})
    print(f"New model: {len(new_layers)} layers (base {recipe['base']} has {base.n_layers}); "
          f"embeddings and output from {recipe['base']}")
    for i, nl in enumerate(new_layers):
        print(f"  layer {i:3d} <- {describe(nl['step'], nl['src'])}")
    if args.preview:
        print("Preview only: nothing was written.")
        return 0

    out = Path(args.output or f"{recipe_path.with_suffix('')}_split").resolve()
    if out.exists() and any(out.iterdir()):
        raise AssembleError(f"{out} already exists and is not empty. Pick another -o.")
    for cat in CATEGORIES:
        (out / cat).mkdir(parents=True, exist_ok=True)

    components, linked, computed = [], 0, 0
    for c in base.other:                                  # embeddings, final norm, output head
        components.append(place(base, c, c["original_name"], out))
        linked += 1
    for i, nl in enumerate(new_layers):
        s, src = nl["step"], nl["src"]
        templates = base.layer(src, s["line"]) if s["op"] != "copy" else parents[s["model"]].layer(src, s["line"])
        for key in sorted(templates):
            new_name = key.replace("{L}", str(i))
            if s["op"] == "copy":
                components.append(place(parents[s["model"]], templates[key], new_name, out))
                linked += 1
            else:
                components.append(compute(parents, s, src, key, new_name, out))
                computed += 1

    meta = copy_mod.deepcopy(base.meta)
    meta["components"] = components
    meta["num_layers"] = len(new_layers)
    meta["tensors_saved"] = len(components)
    meta.pop("edits", None)
    meta["assembled"] = {
        "when": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "recipe": recipe_path.read_text(encoding="utf-8"),
        "parents": {n: str(p.folder) for n, p in parents.items()},
        "layers": [describe(nl["step"], nl["src"]) for nl in new_layers],
    }
    remapped = write_model_files(base, out, [nl["src"] for nl in new_layers], len(new_layers))
    (out / "metadata.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
    print(f"Saved the new model to {out}")
    print(f"  {len(components)} tensors: {linked} linked from the parents, {computed} newly computed")
    if remapped:
        print(f"  config updated: {', '.join(remapped)}")
    print(f"Next: python rejoin_model.py {out} -o <model folder>")
    return 0


def describe(step: dict, src: int) -> str:
    if step["op"] == "copy":
        return f"{step['model']} layer {src}"
    if step["op"] == "blend":
        return "blend " + " + ".join(f"{w} x {m}[{src}]" for m, w in step["pairs"])
    return f"{step['a']}[{src}] + {step['scale']} x ({step['b']}[{src}] - {step['c']}[{src}])"


def new_entry(c: dict, new_name: str) -> dict:
    """The component record under its new name and file."""
    entry = dict(c)
    entry["original_name"] = new_name
    m = LAYER_RE.search(c["name"])
    if m and new_name != c["original_name"]:
        new_layer = LAYER_RE.search(new_name).group(2)
        entry["name"] = c["name"][:m.start(2)] + new_layer + c["name"][m.end(2):]
    stem = entry["name"].replace("/", ".").replace("\\", ".")
    entry["file"] = f"{c['category']}/{stem}.npy"
    return entry


def place(parent: Parent, c: dict, new_name: str, out: Path) -> dict:
    """Unchanged piece: link it (or copy if links aren't possible) under its new name."""
    entry = new_entry(c, new_name)
    dest = out / entry["file"]
    if dest.exists():
        raise AssembleError(f"Two pieces would both be saved as {entry['file']}.")
    try:
        os.link(parent.folder / c["file"], dest)
    except OSError:
        shutil.copy2(parent.folder / c["file"], dest)
    return entry


def compute(parents: dict[str, Parent], s: dict, src: int, key: str, new_name: str, out: Path) -> dict:
    """Blended or task-arithmetic piece: computed in float64, saved like the base's piece."""
    def get(name):
        c = parents[name].layer(src, s["line"])[key]
        return read_float(parents[name].folder, c).astype(np.float64), c

    if s["op"] == "blend":
        total, ref = None, None
        for name, weight in s["pairs"]:
            values, c = get(name)
            ref = ref or c
            total = values * weight if total is None else total + values * weight
        result = total
    else:
        a, ref = get(s["a"])
        b, _ = get(s["b"])
        base_c, _ = get(s["c"])
        result = a + s["scale"] * (b - base_c)
    ref_values = read_float(parents[step_models(s)[0]].folder, ref)
    entry = new_entry(ref, new_name)
    if ref.get("storage") != "raw-bits" and not str(ref["dtype"]).startswith(("float", "bfloat")):
        raise AssembleError(f"{key} holds whole numbers ({ref['dtype']}), which can't be blended.")
    write_like_original(out / entry["file"], result.astype(ref_values.dtype), ref)
    return entry


def write_model_files(base: Parent, out: Path, sources: list[int], count: int) -> list[str]:
    """Copy the base's config and word list, with the layer count and per-layer lists updated."""
    src_dir = base.folder / "model_files"
    if not src_dir.is_dir():
        return []
    (out / "model_files").mkdir(exist_ok=True)
    changed = []
    for f in src_dir.iterdir():
        if not f.is_file():
            continue
        if f.name != "config.json":
            shutil.copy2(f, out / "model_files" / f.name)
            continue
        config = json.loads(f.read_text(encoding="utf-8"))
        targets = [config] + [v for v in config.values() if isinstance(v, dict)]  # e.g. text_config
        for cfg in targets:
            old = next((cfg[k] for k in LAYER_COUNT_KEYS if isinstance(cfg.get(k), int)), None)
            if old is None:
                continue
            for k in LAYER_COUNT_KEYS:
                if isinstance(cfg.get(k), int):
                    cfg[k] = count
                    changed.append(f"{k} {old} -> {count}")
            for k, v in list(cfg.items()):
                if isinstance(v, list) and len(v) == old and old > 1:
                    cfg[k] = [v[i] for i in sources]
                    changed.append(f"{k} follows its layers")
        (out / "model_files" / f.name).write_text(json.dumps(config, indent=2), encoding="utf-8")
    return changed


if __name__ == "__main__":
    sys.exit(main())
