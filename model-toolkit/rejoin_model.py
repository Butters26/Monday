#!/usr/bin/env python3
"""
Pack a split folder (from split_model.py, or an edited one from edit_model.py)
back into a normal, runnable model folder:

  <out>/model.safetensors                (or model-00001-of-0000N.safetensors + index)
  <out>/config.json, tokenizer files     (from the split's model_files/)

Every tensor goes back under its original name and in its original number type
(bfloat16 stays bfloat16, fp8 stays fp8), so the result loads anywhere the
original did: transformers, vLLM, llama.cpp's converter, or Ollama
("FROM <out>" in a Modelfile, for model families Ollama can import).

Usage:
  python rejoin_model.py my_split -o my_model
  python rejoin_model.py my_split -o my_model --check original_model_folder
  python rejoin_model.py my_split -o my_model --dtype bfloat16 --shard-size 5

--check compares every tensor with the original model, byte for byte, and
reports which ones are identical and which ones differ (an edit should only
show up where you edited).

Lossless GGUF splits rebuild a native GGUF with the original bytes.
Legacy decoded GGUF splits require re-splitting from the original GGUF.
"""

from __future__ import annotations

import argparse
import json
import shutil
import struct
import sys
from pathlib import Path

import numpy as np

# number type -> (safetensors code, bytes per number)
CODES = {
    "float64": ("F64", 8), "float32": ("F32", 4), "float16": ("F16", 2), "bfloat16": ("BF16", 2),
    "float8_e4m3fn": ("F8_E4M3", 1), "float8_e5m2": ("F8_E5M2", 1),
    "int64": ("I64", 8), "int32": ("I32", 4), "int16": ("I16", 2), "int8": ("I8", 1),
    "uint64": ("U64", 8), "uint32": ("U32", 4), "uint16": ("U16", 2), "uint8": ("U8", 1), "bool": ("BOOL", 1),
}
GGUF_MARKERS = ("q4_", "q5_", "q6_", "q8_", "q2_", "q3_", "iq", "tq")


class RejoinError(Exception):
    pass


def main() -> int:
    ap = argparse.ArgumentParser(description="Pack a split folder back into a runnable model folder.",
                                 formatter_class=argparse.RawDescriptionHelpFormatter, epilog=__doc__)
    ap.add_argument("split_dir", help="Folder made by split_model.py or edit_model.py")
    ap.add_argument("-o", "--output", help="Output model folder. Default: <split_dir>_model")
    ap.add_argument("--dtype", default="keep", choices=["keep", "float32", "bfloat16", "float16"],
                    help="Number type for floating-point weights. keep = each tensor's original type (default)")
    ap.add_argument("--shard-size", type=float, default=5.0, help="Largest file size in GB (default 5)")
    ap.add_argument("--config", help="Folder (or Hugging Face name) to take config/tokenizer files from, "
                                     "if the split has no model_files/ (splits made before that was added)")
    ap.add_argument("--check", help="Original model folder or .safetensors file to compare against, byte for byte")
    args = ap.parse_args()
    try:
        return run(args)
    except RejoinError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


def run(args) -> int:
    split = Path(args.split_dir).resolve()
    from gguf_roundtrip import MANIFEST, GGUFError, rejoin_gguf
    if (split / MANIFEST).is_file():
        if args.dtype != "keep" or args.config is not None or args.shard_size != 5.0:
            raise RejoinError("Lossless GGUF rebuild does not change dtype, metadata, or sharding.")
        out = Path(args.output or f"{split}_model").resolve()
        try:
            rejoin_gguf(split, out, Path(args.check) if args.check else None)
        except (GGUFError, OSError, ValueError) as exc:
            raise RejoinError(str(exc)) from exc
        return 0
    meta_path = split / "metadata.json"
    if not meta_path.is_file():
        raise RejoinError(f"{split} is not a split folder (no metadata.json).")
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    comps = meta["components"]
    if any(str(c["dtype"]).lower().startswith(GGUF_MARKERS) for c in comps) or any(c["original_name"].startswith("blk.") for c in comps):
        raise RejoinError("This split came from a GGUF file. Its compressed blocks were turned into float32 and its names "
                          "follow llama.cpp's scheme. Re-split the original GGUF without --decode-gguf to rebuild it exactly.")
    out = Path(args.output or f"{split}_model").resolve()
    if out.exists() and any(out.iterdir()):
        raise RejoinError(f"{out} already exists and is not empty. Pick another -o.")
    out.mkdir(parents=True, exist_ok=True)

    # Work out every tensor's final type and size first, so shards can be planned and the
    # data streamed one tensor at a time (a 140 GB model never has to fit in memory).
    plan = []
    for c in comps:
        target = target_dtype(c, args.dtype)
        n = int(np.prod(c["shape"])) if c["shape"] else 1
        plan.append({"comp": c, "dtype": target, "nbytes": n * CODES[target][1]})

    limit = int(args.shard_size * 1024**3)
    shards: list[list[dict]] = [[]]
    size = 0
    for item in plan:
        if shards[-1] and size + item["nbytes"] > limit:
            shards.append([])
            size = 0
        shards[-1].append(item)
        size += item["nbytes"]

    total = sum(i["nbytes"] for i in plan)
    names = (["model.safetensors"] if len(shards) == 1 else
             [f"model-{i + 1:05d}-of-{len(shards):05d}.safetensors" for i in range(len(shards))])
    weight_map = {}
    converted = 0
    for name, shard in zip(names, shards):
        converted += write_shard(out / name, shard, split)
        for item in shard:
            weight_map[item["comp"]["original_name"]] = name
        print(f"  wrote {name}  ({len(shard)} tensors, {fmt_size(sum(i['nbytes'] for i in shard))})")
    if len(shards) > 1:
        (out / "model.safetensors.index.json").write_text(
            json.dumps({"metadata": {"total_size": total}, "weight_map": weight_map}, indent=2), encoding="utf-8")

    files = copy_model_files(split, out, args.config)
    print(f"Rejoined {len(plan)} tensors ({fmt_size(total)}) into {out}")
    if converted:
        print(f"  {converted} tensor(s) were stored as float32 in the split and converted back to their original type")
    if files:
        print(f"  settings and word list: {', '.join(files)}")
    else:
        print("WARNING: no config.json found, so this folder holds the weights but can't be loaded as a model yet. "
              "Rerun with --config <original model folder or Hugging Face name>.", file=sys.stderr)
    edits = meta.get("edits", [])
    if edits:
        print(f"  includes {len(edits)} edit(s) from edit_model.py")

    if args.check:
        return check_against(out, Path(args.check), plan, edits)
    return 0


def target_dtype(c: dict, choice: str) -> str:
    original = c["dtype"]
    if original not in CODES:
        raise RejoinError(f"{c['name']} has number type {original}, which can't be written back.")
    is_float = original.startswith(("float", "bfloat"))
    return choice if (choice != "keep" and is_float) else original


def load_values(split: Path, c: dict) -> np.ndarray:
    arr = np.load(split / c["file"], mmap_mode="r")
    if c.get("storage") == "raw-bits":
        return arr  # already the original bits
    return arr


def to_bytes(split: Path, item: dict) -> tuple[bytes, bool]:
    """The tensor's bytes in its final type. Second value: whether a conversion was needed."""
    c, target = item["comp"], item["dtype"]
    arr = load_values(split, c)
    raw_bits = c.get("storage") == "raw-bits"
    if raw_bits and target == c["dtype"]:
        return np.ascontiguousarray(arr).tobytes(), False
    values = bits_to_float(np.asarray(arr), c["dtype"]) if raw_bits else np.asarray(arr)
    if target == "bfloat16":
        return float_to_bf16_bits(values.astype(np.float32)).tobytes(), True
    if target.startswith("float8"):
        import torch
        return torch.from_numpy(np.ascontiguousarray(values, dtype=np.float32)).to(getattr(torch, target)).view(torch.uint8).numpy().tobytes(), True
    np_type = np.dtype("bool" if target == "bool" else target)
    converted = values.dtype != np_type
    return np.ascontiguousarray(values.astype(np_type, copy=False)).tobytes(), converted


def write_shard(path: Path, shard: list[dict], split: Path) -> int:
    header = {"__metadata__": {"format": "pt"}}
    offset = 0
    for item in shard:
        c = item["comp"]
        header[c["original_name"]] = {"dtype": CODES[item["dtype"]][0], "shape": c["shape"],
                                      "data_offsets": [offset, offset + item["nbytes"]]}
        offset += item["nbytes"]
    head = json.dumps(header, separators=(",", ":")).encode("utf-8")
    head += b" " * ((8 - len(head) % 8) % 8)
    converted = 0
    with open(path, "wb") as fh:
        fh.write(struct.pack("<Q", len(head)))
        fh.write(head)
        for item in shard:
            data, was_converted = to_bytes(split, item)
            if len(data) != item["nbytes"]:
                raise RejoinError(f"{item['comp']['name']}: expected {item['nbytes']} bytes, got {len(data)}.")
            fh.write(data)
            converted += was_converted
    return converted


def copy_model_files(split: Path, out: Path, config_src: str | None) -> list[str]:
    copied = []
    src_dir = split / "model_files"
    if src_dir.is_dir():
        for f in sorted(src_dir.iterdir()):
            if f.is_file():
                shutil.copy2(f, out / f.name)
                copied.append(f.name)
    if config_src and "config.json" not in copied:
        path = Path(config_src).expanduser()
        if path.is_file():
            path = path.parent
        if not path.is_dir():
            try:
                from huggingface_hub import snapshot_download
                path = Path(snapshot_download(config_src, allow_patterns=["*.json", "*.model", "*.txt", "*.jinja"]))
            except Exception as exc:
                raise RejoinError(f"Could not get config files from {config_src}: {exc}")
        for f in sorted(path.iterdir()):
            if f.is_file() and (f.suffix in (".json", ".model", ".txt", ".jinja")) and not f.name.endswith(".index.json") \
                    and f.name != "metadata.json" and not (out / f.name).exists():
                shutil.copy2(f, out / f.name)
                copied.append(f.name)
    return copied


# ---- comparing with the original ----------------------------------------------------------

def read_safetensors_index(path: Path) -> dict:
    """name -> (file, dtype code, shape, start, end) for a .safetensors file or folder."""
    files = [path] if path.is_file() else sorted(path.glob("*.safetensors"))
    if not files:
        raise RejoinError(f"No .safetensors files in {path} to compare with.")
    index = {}
    for f in files:
        with open(f, "rb") as fh:
            n = struct.unpack("<Q", fh.read(8))[0]
            header = json.loads(fh.read(n))
        header.pop("__metadata__", None)
        for name, info in header.items():
            a, b = info["data_offsets"]
            index[name] = (f, info["dtype"], info["shape"], 8 + n + a, 8 + n + b)
    return index


def check_against(out: Path, original: Path, plan: list[dict], edits: list) -> int:
    print(f"Comparing with {original} ...")
    orig = read_safetensors_index(original)
    new = read_safetensors_index(out)
    identical, different, missing = [], [], []
    for name, (f, dtype, shape, a, b) in orig.items():
        if name not in new:
            missing.append(name)
            continue
        nf, ndtype, nshape, na, nb = new[name]
        same = dtype == ndtype and shape == nshape and read_range(f, a, b) == read_range(nf, na, nb)
        (identical if same else different).append(name)
    extra = [n for n in new if n not in orig]
    print(f"  identical: {len(identical)} of {len(orig)} tensors")
    if different:
        print(f"  different: {len(different)}  ({', '.join(different[:6])}{' ...' if len(different) > 6 else ''})")
    if missing:
        print(f"  missing from the rejoined model: {', '.join(missing[:6])}")
    if extra:
        print(f"  not in the original: {', '.join(extra[:6])}")
    edited = {c["file"] for e in edits for c in e.get("changed", [])}
    names_edited = {i["comp"]["original_name"] for i in plan if i["comp"]["file"] in edited}
    unexpected = [n for n in different if n not in names_edited]
    if unexpected or missing:
        print("Result: the rejoined model does NOT match the original outside the edited tensors.")
        return 2
    print("Result: every tensor matches the original" + (" except the ones you edited." if different else ", byte for byte."))
    return 0


def read_range(path: Path, a: int, b: int) -> bytes:
    with open(path, "rb") as fh:
        fh.seek(a)
        return fh.read(b - a)


# ---- number conversions (same rules as split_model.py / edit_model.py) ----

def bits_to_float(bits: np.ndarray, dtype: str) -> np.ndarray:
    if dtype == "bfloat16":
        return (bits.astype(np.uint32) << 16).view(np.float32)
    import torch
    return torch.from_numpy(np.ascontiguousarray(bits)).view(getattr(torch, dtype)).float().numpy()


def float_to_bf16_bits(x: np.ndarray) -> np.ndarray:
    bits = x.view(np.uint32).astype(np.uint64)
    out = ((bits + 0x7FFF + ((bits >> 16) & 1)) >> 16).astype(np.uint16)
    nan = np.isnan(x)
    out[nan] = ((x.view(np.uint32)[nan] >> 16) | 0x40).astype(np.uint16)
    return out


def fmt_size(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n} B" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n} B"


if __name__ == "__main__":
    sys.exit(main())
