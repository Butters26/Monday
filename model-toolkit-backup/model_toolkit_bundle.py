#!/usr/bin/env python3
import subprocess
import sys
import tempfile
from pathlib import Path

TOOLS = {
    "split": "split_model.py",
    "rejoin": "rejoin_model.py",
    "edit": "edit_model.py",
    "assemble": "assemble_model.py",
    "mimic": "mimic.py",
    "train": "train_model.py",
}


def main(args):
    if not args or args[0] in ("-h", "--help"):
        print("Usage: python model_toolkit.py {split,rejoin,edit,assemble,mimic,train} [tool arguments]")
        return 0
    command, *options = args
    if command not in TOOLS:
        print(f"Unknown command: {command}", file=sys.stderr)
        return 2
    with tempfile.TemporaryDirectory(prefix="model-toolkit-") as tmp:
        work = Path(tmp)
        for name, source in SOURCES.items():
            (work / name).write_bytes(source.encode("utf-8"))
        return subprocess.run([sys.executable, str(work / TOOLS[command]), *options]).returncode


SOURCES = {
'split_model.py': r'''#!/usr/bin/env python3
"""
Split an AI model into its separate pieces and save each one as a .npy file.

Accepts:
  - a folder holding a model (single file or sharded)
  - one weight file: .safetensors, .bin, .pt, .pth, .ckpt, .gguf
  - a shard index file (*.index.json)
  - a Hugging Face name like "gpt2" or "meta-llama/Llama-3.2-1B"

Every number type is handled. Types numpy cannot store (bfloat16, fp8, GGUF
quantized blocks, torch quantized tensors) are converted to float32, and the
original type is recorded in metadata.json.

--keep-dtype: keep bfloat16 and fp8 at their original size instead. Their raw
bits are saved (bfloat16 as uint16, fp8 as uint8) and metadata.json marks them
with "storage": "raw-bits" and the real type. Use this for big models: a bf16
70B model stays ~140 GB instead of doubling. Single-file GGUFs now default to a lossless packed split. Use --decode-gguf
only for the old float-array inspection workflow; it cannot rebuild GGUF.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import struct
import sys
from pathlib import Path

import numpy as np


LAYER_RE = re.compile(r"(?:^|\.)(?:h|layers|layer|blocks|block|blk)\.(\d+)\.")
STRIP_PREFIXES = ("transformer.", "model.", "module.", "_orig_mod.")
CATEGORIES = ("embeddings", "attention", "feed_forward", "layer_norm", "output", "other")
TORCH_SUFFIXES = (".bin", ".pt", ".pth", ".ckpt")
ALL_SUFFIXES = (".safetensors", ".gguf") + TORCH_SUFFIXES
# bfloat16 / fp8 kept as raw bits when --keep-dtype is on.
KEEP_DTYPE = False
RAW_BIT_TYPES = {"bfloat16": np.uint16, "float8_e4m3fn": np.uint8, "float8_e5m2": np.uint8}
# Small files a model needs to run (settings and word list). Copied into
# <split>/model_files so rejoin_model.py can rebuild a runnable model.
MODEL_FILES = ("config.json", "generation_config.json", "tokenizer.json", "tokenizer_config.json",
               "special_tokens_map.json", "tokenizer.model", "vocab.json", "merges.txt", "vocab.txt",
               "added_tokens.json", "chat_template.jinja", "chat_template.json", "preprocessor_config.json")
# Files that sit next to weights but are not model weights.
NOT_WEIGHTS = ("optimizer", "scheduler", "rng_state", "training_args", "trainer_state", "scaler")


# --------------------------------------------------------------------------
# main
# --------------------------------------------------------------------------

def main() -> int:
    parser = argparse.ArgumentParser(
        description="Split an AI model into separate pieces (embeddings, attention, and so on) and save each piece as a .npy file."
    )
    parser.add_argument("model", help="A folder, a weight file, an index .json, or a Hugging Face name like gpt2")
    parser.add_argument("-o", "--output", help="Folder to save the pieces. Default: <model name>_components")
    parser.add_argument("--keep-dtype", action="store_true",
                        help="Keep bfloat16/fp8 at original size (saved as raw bits) instead of converting to float32")
    parser.add_argument("--decode-gguf", action="store_true",
                        help="Export GGUF as inspectable arrays instead of a lossless split")
    args = parser.parse_args()
    global KEEP_DTYPE
    KEEP_DTYPE = args.keep_dtype

    print("=== Splitting the model into pieces ===")
    print(f"Source: {args.model}")

    try:
        weight_files, config_dir, source_label = resolve_model(args.model)
    except UserError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    is_gguf = all(p.suffix.lower() == ".gguf" for p in weight_files)
    config = {} if is_gguf else load_config(config_dir)

    print("Weight files I will read:")
    for path in weight_files:
        print(f"  {path.name}  ({format_size(path.stat().st_size)})")

    out_dir = Path(args.output) if args.output else Path(f"{safe_folder_name(source_label)}_components")
    out_dir = out_dir.resolve()
    if is_gguf and not args.decode_gguf:
        from gguf_roundtrip import GGUFError, split_gguf
        try:
            if len(weight_files) != 1:
                raise GGUFError("Lossless splitting currently supports one GGUF file at a time.")
            split_gguf(weight_files[0], out_dir)
            return 0
        except (GGUFError, OSError, ValueError) as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 1
    for name in CATEGORIES:
        (out_dir / name).mkdir(parents=True, exist_ok=True)
    print(f"Saving pieces into: {out_dir}")
    print()

    saved: list[dict] = []
    failed: list[tuple[str, str]] = []
    seen_raw: set[str] = set()
    used_files: set[str] = set()
    gguf_meta: dict = {}

    for weight_path in weight_files:
        print(f"Reading {weight_path.name}...")
        try:
            for raw_name, array, orig_dtype in iter_tensors(weight_path, gguf_meta):
                if raw_name in seen_raw:
                    continue
                seen_raw.add(raw_name)
                try:
                    record = save_tensor(out_dir, raw_name, array, orig_dtype, used_files)
                except Exception as exc:  # one bad tensor should not stop the rest
                    failed.append((raw_name, str(exc)))
                    print(f"  FAILED {raw_name}: {exc}")
                    continue
                saved.append(record)
                shape = " x ".join(str(n) for n in record["shape"]) or "scalar"
                if record.get("storage") == "raw-bits":
                    note = " (kept, raw bits)"
                else:
                    note = "" if record["dtype"] == record["saved_dtype"] else f" -> saved as {record['saved_dtype']}"
                print(f"  saved {record['file']}  shape {shape}  {record['dtype']}{note}")
                del array
        except UserError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 1
        except Exception as exc:
            print(f"ERROR: Could not read {weight_path.name}: {type(exc).__name__}: {exc}", file=sys.stderr)
            return 1

    if not saved:
        print("ERROR: Nothing was extracted. No model weights could be read.", file=sys.stderr)
        return 1

    if gguf_meta and not config:
        config = config_from_gguf(gguf_meta)

    infer = infer_from_tensors(saved)
    metadata = {
        "source": source_label,
        "model_type": config.get("model_type") or infer.get("model_type") or "unknown",
        "vocab_size": first_int(config, ("vocab_size",), infer.get("vocab_size")),
        "hidden_size": first_int(config, ("hidden_size", "n_embd", "d_model", "dim"), infer.get("hidden_size")),
        "num_layers": first_int(config, ("num_hidden_layers", "n_layer", "num_layers", "n_layers"), infer.get("num_layers")),
        "num_heads": first_int(config, ("num_attention_heads", "n_head", "num_heads", "n_heads"), infer.get("num_heads")),
        "max_seq_len": first_int(
            config,
            ("max_position_embeddings", "n_positions", "max_seq_len", "max_sequence_length", "n_ctx"),
            infer.get("max_seq_len"),
        ),
        "tensors_saved": len(saved),
        "tensors_failed": [{"name": n, "error": e} for n, e in failed],
        "components": saved,
    }
    kept = copy_model_files(config_dir, out_dir)
    metadata["model_files"] = kept
    meta_path = out_dir / "metadata.json"
    meta_path.write_text(json.dumps(metadata, indent=2), encoding="utf-8")

    counts: dict[str, int] = {}
    for item in saved:
        counts[item["category"]] = counts.get(item["category"], 0) + 1
    print()
    print("=== Done ===")
    print(f"Model type: {metadata['model_type']}")
    for label, key in (("Vocabulary", "vocab_size"), ("Hidden size", "hidden_size"),
                       ("Layers", "num_layers"), ("Attention heads", "num_heads")):
        if metadata[key] is not None:
            print(f"{label}: {metadata[key]}")
    print(f"Saved {len(saved)} tensors into {out_dir}")
    for category in CATEGORIES:
        print(f"  {category}: {counts.get(category, 0)} files")
    print(f"Metadata written to {meta_path}")
    if kept:
        print(f"Model settings and word list kept in model_files/: {', '.join(kept)}")
    if failed:
        print(f"WARNING: {len(failed)} tensors could not be saved. They are listed in metadata.json.", file=sys.stderr)
        return 2
    return 0


class UserError(Exception):
    pass


def copy_model_files(config_dir: Path, out_dir: Path) -> list[str]:
    import shutil
    kept = []
    for name in MODEL_FILES:
        src = config_dir / name
        if src.is_file():
            (out_dir / "model_files").mkdir(exist_ok=True)
            shutil.copy2(src, out_dir / "model_files" / name)
            kept.append(name)
    return kept


def save_tensor(out_dir: Path, raw_name: str, array: np.ndarray, orig_dtype: str, used_files: set[str]) -> dict:
    stripped = strip_prefix(raw_name)
    category = categorize(stripped)
    stem = sanitize_filename(stripped)
    rel = f"{category}/{stem}.npy"
    # Two different raw names can strip to the same name; never overwrite.
    if rel.lower() in used_files:
        stem = sanitize_filename(raw_name)
        rel = f"{category}/{stem}.npy"
        n = 2
        while rel.lower() in used_files:
            rel = f"{category}/{stem}__{n}.npy"
            n += 1
    used_files.add(rel.lower())
    np.save(out_dir / rel, np.ascontiguousarray(array), allow_pickle=False)
    record = {
        "name": stripped,
        "original_name": raw_name,
        "category": category,
        "file": rel,
        "shape": list(array.shape),
        "dtype": orig_dtype,
        "saved_dtype": str(array.dtype),
    }
    if KEEP_DTYPE and orig_dtype in RAW_BIT_TYPES and array.dtype == RAW_BIT_TYPES[orig_dtype]:
        # The file holds the original bits; read it back with .view(<real type>).
        record["saved_dtype"] = orig_dtype
        record["storage"] = "raw-bits"
        record["bits_dtype"] = str(array.dtype)
    return record


# --------------------------------------------------------------------------
# finding the files
# --------------------------------------------------------------------------

def resolve_model(src: str) -> tuple[list[Path], Path, str]:
    path = Path(src).expanduser()
    if path.is_file():
        path = path.resolve()
        print(f"Using local file: {path}")
        if path.name.endswith(".index.json"):
            files = files_from_index(path)
            if not files:
                raise UserError(f"{path.name} does not list any weight files.")
            return files, path.parent, path.parent.name
        if path.suffix.lower() not in ALL_SUFFIXES:
            raise UserError(f"I don't know how to read {path.suffix} files. Supported: {', '.join(ALL_SUFFIXES)}")
        # Only the file that was asked for, nothing else from the folder.
        return [path], path.parent, path.stem
    if path.is_dir():
        path = path.resolve()
        print(f"Using local folder: {path}")
        files = find_weight_files(path)
        if not files:
            raise UserError("I could not find any weight files in that folder.")
        return files, path, path.name or "model"
    return download_from_hub(src)


def download_from_hub(src: str) -> tuple[list[Path], Path, str]:
    # Must be set before huggingface_hub is imported; it reads this at import time.
    os.environ.setdefault("HF_HUB_DISABLE_XET", "1")
    try:
        from huggingface_hub import HfApi, snapshot_download
    except ImportError:
        raise UserError(
            f"There is no local file or folder named {src!r}, and huggingface_hub is not installed "
            "so I cannot download it. Install it (pip install huggingface_hub) or pass a local path."
        )

    print(f"No local file or folder named {src!r}. Looking it up on Hugging Face...")
    try:
        repo_files = HfApi().list_repo_files(src)
    except Exception as exc:
        raise UserError(f"Could not look up '{src}' on Hugging Face (wrong name, private model, or no internet). {exc}")

    # Download one format only: safetensors if it exists, otherwise PyTorch, otherwise GGUF.
    top = [f for f in repo_files if "/" not in f]
    if any(f.endswith(".safetensors") for f in top):
        patterns = ["*.safetensors", "*.safetensors.index.json"]
    elif any(f.endswith(TORCH_SUFFIXES) for f in top):
        patterns = ["*.bin", "*.bin.index.json", "*.pt", "*.pth", "*.ckpt"]
    elif any(f.endswith(".gguf") for f in top):
        ggufs = [f for f in top if f.endswith(".gguf")]
        if len(ggufs) > 1:
            raise UserError(
                f"'{src}' has {len(ggufs)} different GGUF files. Download the one you want and pass its path:\n  "
                + "\n  ".join(ggufs)
            )
        patterns = ggufs
    else:
        raise UserError(f"'{src}' has no weight files I can read in its main folder.")
    patterns += list(MODEL_FILES)

    print(f"Downloading: {', '.join(patterns)}")
    try:
        local_dir = Path(snapshot_download(repo_id=src, allow_patterns=patterns))
    except Exception as exc:
        raise UserError(f"Could not download '{src}' from Hugging Face. {exc}")
    print(f"Download finished. Files are in: {local_dir}")
    files = find_weight_files(local_dir)
    if not files:
        raise UserError("The download finished but contained no weight files I can read.")
    return files, local_dir, src.replace("/", "_")


def find_weight_files(model_dir: Path) -> list[Path]:
    # Prefer safetensors, then PyTorch, then GGUF. Shard indexes win over guessing.
    idx = sorted(model_dir.glob("*.safetensors.index.json"))
    if idx:
        return files_from_index(idx[0])
    st = visible(model_dir.glob("*.safetensors"))
    if st:
        return st

    idx = sorted(model_dir.glob("*.bin.index.json"))
    if idx:
        return files_from_index(idx[0])
    for suffix in TORCH_SUFFIXES:
        found = visible(model_dir.glob(f"*{suffix}"))
        if found:
            return found

    ggufs = visible(model_dir.glob("*.gguf"))
    if len(ggufs) > 1:
        raise UserError(
            "That folder has several GGUF files (usually different quantizations of the same model). "
            "Pass the one you want:\n  " + "\n  ".join(p.name for p in ggufs)
        )
    return ggufs


def visible(paths) -> list[Path]:
    return sorted(
        p for p in paths
        if p.is_file() and not p.name.startswith(".") and not any(w in p.name.lower() for w in NOT_WEIGHTS)
    )


def files_from_index(index_path: Path) -> list[Path]:
    try:
        data = json.loads(index_path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise UserError(f"Could not read {index_path.name}: {exc}")
    names: list[str] = []
    for name in (data.get("weight_map") or {}).values():
        if name not in names:
            names.append(name)
    missing = [n for n in names if not (index_path.parent / n).is_file()]
    if missing:
        raise UserError(
            f"{index_path.name} lists {len(names)} shard files but {len(missing)} are missing:\n  "
            + "\n  ".join(missing)
        )
    return [index_path.parent / n for n in names]


def load_config(model_dir: Path) -> dict:
    config_path = model_dir / "config.json"
    if not config_path.is_file():
        print("No config.json found. I will read sizes from the tensor shapes instead.")
        return {}
    try:
        config = json.loads(config_path.read_text(encoding="utf-8"))
    except Exception as exc:
        print(f"Warning: could not read config.json ({exc}). I will use tensor shapes instead.")
        return {}
    # Multimodal configs keep the language model sizes in text_config.
    if isinstance(config.get("text_config"), dict):
        merged = dict(config["text_config"])
        merged.update({k: v for k, v in config.items() if k != "text_config" and k not in merged})
        config = merged
    print(f"Found config.json: this is a {config.get('model_type', 'unknown')} model.")
    return config


# --------------------------------------------------------------------------
# reading tensors
# --------------------------------------------------------------------------

def iter_tensors(path: Path, gguf_meta: dict):
    suffix = path.suffix.lower()
    if suffix == ".safetensors":
        yield from iter_safetensors(path)
    elif suffix == ".gguf":
        yield from iter_gguf(path, gguf_meta)
    elif suffix in TORCH_SUFFIXES:
        yield from iter_torch(path)
    else:
        raise UserError(f"Unsupported weight file type: {suffix}")


# safetensors is read directly (no torch, no safetensors package) so that
# every dtype, including bfloat16 and fp8, can be converted.
ST_DTYPES = {
    "F64": np.float64, "F32": np.float32, "F16": np.float16,
    "I64": np.int64, "I32": np.int32, "I16": np.int16, "I8": np.int8,
    "U64": np.uint64, "U32": np.uint32, "U16": np.uint16, "U8": np.uint8,
    "BOOL": np.bool_,
}
ST_NAMES = {k: np.dtype(v).name for k, v in ST_DTYPES.items()} | {
    "BF16": "bfloat16", "F8_E4M3": "float8_e4m3fn", "F8_E4M3FN": "float8_e4m3fn", "F8_E5M2": "float8_e5m2",
}


def iter_safetensors(path: Path):
    with open(path, "rb") as fh:
        header_len = struct.unpack("<Q", fh.read(8))[0]
        header = json.loads(fh.read(header_len))
    header.pop("__metadata__", None)
    data_start = 8 + header_len
    mm = np.memmap(path, dtype=np.uint8, mode="r")
    print(f"  Found {len(header)} tensors in this file. Saving one at a time...")
    for key, info in header.items():
        dtype = info["dtype"]
        shape = tuple(info["shape"])
        start, end = info["data_offsets"]
        raw = mm[data_start + start : data_start + end]
        yield key, decode_raw(raw, dtype, shape), ST_NAMES.get(dtype, dtype.lower())
    del mm


def decode_raw(raw: np.ndarray, dtype: str, shape: tuple) -> np.ndarray:
    if dtype in ST_DTYPES:
        return np.array(raw.view(ST_DTYPES[dtype]).reshape(shape))
    if KEEP_DTYPE and dtype == "BF16":
        return np.array(raw.view(np.uint16).reshape(shape))
    if KEEP_DTYPE and dtype in ("F8_E4M3", "F8_E4M3FN", "F8_E5M2"):
        return np.array(raw.reshape(shape))
    if dtype == "BF16":
        bits = raw.view(np.uint16).astype(np.uint32) << 16
        return bits.view(np.float32).reshape(shape)
    if dtype in ("F8_E4M3", "F8_E4M3FN"):
        return FP8_E4M3[raw].reshape(shape)
    if dtype == "F8_E5M2":
        return FP8_E5M2[raw].reshape(shape)
    raise ValueError(f"unknown safetensors dtype {dtype}")


def _fp8_table(exp_bits: int, man_bits: int, fn: bool) -> np.ndarray:
    bias = (1 << (exp_bits - 1)) - 1
    table = np.zeros(256, dtype=np.float32)
    for b in range(256):
        sign = -1.0 if b & 0x80 else 1.0
        e = (b >> man_bits) & ((1 << exp_bits) - 1)
        m = b & ((1 << man_bits) - 1)
        if fn and e == (1 << exp_bits) - 1 and m == (1 << man_bits) - 1:
            v = np.nan  # E4M3FN: only all-ones is NaN, no infinity
        elif not fn and e == (1 << exp_bits) - 1:
            v = np.inf if m == 0 else np.nan
        elif e == 0:
            v = (m / (1 << man_bits)) * 2.0 ** (1 - bias)
        else:
            v = (1 + m / (1 << man_bits)) * 2.0 ** (e - bias)
        table[b] = sign * v
    return table


FP8_E4M3 = _fp8_table(4, 3, fn=True)
FP8_E5M2 = _fp8_table(5, 2, fn=False)


def iter_torch(path: Path):
    try:
        import torch
    except ImportError:
        raise UserError(f"{path.name} is a PyTorch file, which needs the torch package. Install torch, or use a .safetensors file.")

    try:
        raw = torch.load(str(path), map_location="cpu", weights_only=True, mmap=True)
    except Exception:
        # mmap only works for the newer zip format; old files load fully.
        raw = torch.load(str(path), map_location="cpu", weights_only=True)

    tensors = flatten_state(raw)
    if not tensors:
        raise UserError(f"{path.name} does not contain any weight tensors.")
    print(f"  Found {len(tensors)} tensors in this file. Saving one at a time...")
    for key in list(tensors):
        tensor = tensors.pop(key)
        orig = str(tensor.dtype).replace("torch.", "")
        yield key, torch_to_numpy(tensor), orig
    del raw


def flatten_state(obj, prefix: str = "") -> dict:
    """Pull every tensor out of a checkpoint, including nested ones like
    {"state_dict": {...}} or {"model": {...}, "optimizer": {...}}."""
    import torch
    out: dict = {}
    if isinstance(obj, torch.Tensor):
        out[prefix.rstrip(".")] = obj
        return out
    if isinstance(obj, dict):
        # Lightning / training checkpoints: use the weights, skip optimizer state.
        for wrapper in ("state_dict", "model_state_dict", "model", "module", "ema"):
            if wrapper in obj and isinstance(obj[wrapper], dict) and not prefix:
                return flatten_state(obj[wrapper])
        for k, v in obj.items():
            if str(k).lower() in ("optimizer", "optimizer_states", "lr_schedulers", "scheduler"):
                continue
            out.update(flatten_state(v, f"{prefix}{k}."))
    elif isinstance(obj, (list, tuple)):
        for i, v in enumerate(obj):
            out.update(flatten_state(v, f"{prefix}{i}."))
    return out


def torch_to_numpy(t) -> np.ndarray:
    import torch
    t = t.detach().cpu()
    if t.is_quantized:
        t = t.dequantize()
    if t.layout != torch.strided:
        t = t.to_dense()
    if t.is_complex():
        return t.resolve_conj().numpy()
    if KEEP_DTYPE and t.dtype == torch.bfloat16:
        return t.contiguous().view(torch.uint16).numpy()
    if KEEP_DTYPE and t.dtype in (torch.float8_e4m3fn, torch.float8_e5m2):
        return t.contiguous().view(torch.uint8).numpy()
    # numpy has no bfloat16 / fp8; convert those to float32 before .numpy().
    numpy_ok = (torch.float64, torch.float32, torch.float16, torch.int64, torch.int32,
                torch.int16, torch.int8, torch.uint8, torch.bool)
    if t.dtype not in numpy_ok:
        t = t.to(torch.float32)
    return t.contiguous().numpy()


def iter_gguf(path: Path, gguf_meta: dict):
    try:
        from gguf import GGUFReader
        from gguf.quants import dequantize
    except ImportError:
        raise UserError(f"{path.name} is a GGUF file, which needs the gguf package. Install it with: pip install gguf")

    reader = GGUFReader(str(path))
    for field in reader.fields.values():
        try:
            gguf_meta[field.name] = field.contents()
        except Exception:
            pass
    print(f"  Found {len(reader.tensors)} tensors in this file. Saving one at a time...")
    for t in reader.tensors:
        qtype = t.tensor_type.name
        if qtype in ("F32", "F16", "F64", "I8", "I16", "I32", "I64"):
            arr = np.array(t.data)
        else:
            # Quantized (Q4_K, Q8_0, BF16 and so on): turn back into real numbers.
            arr = np.asarray(dequantize(t.data, t.tensor_type), dtype=np.float32)
        shape = tuple(int(n) for n in reversed(t.shape.tolist()))  # GGUF stores dims backwards
        if arr.size == int(np.prod(shape)):
            arr = arr.reshape(shape)
        names = {"F32": "float32", "F16": "float16", "F64": "float64", "I8": "int8", "I16": "int16", "I32": "int32", "I64": "int64"}
        yield t.name, arr, names.get(qtype, qtype.lower())


def config_from_gguf(meta: dict) -> dict:
    arch = meta.get("general.architecture")
    if not isinstance(arch, str):
        return {}
    def get(key):
        v = meta.get(f"{arch}.{key}")
        return v if isinstance(v, int) else None
    cfg = {"model_type": arch}
    for ours, theirs in (("num_hidden_layers", "block_count"), ("hidden_size", "embedding_length"),
                         ("num_attention_heads", "attention.head_count"),
                         ("max_position_embeddings", "context_length"), ("vocab_size", "vocab_size")):
        if get(theirs) is not None:
            cfg[ours] = get(theirs)
    return cfg


# --------------------------------------------------------------------------
# naming and sorting
# --------------------------------------------------------------------------

def strip_prefix(name: str) -> str:
    stripped = name
    changed = True
    while changed:
        changed = False
        for prefix in STRIP_PREFIXES:
            if stripped.startswith(prefix) and len(stripped) > len(prefix):
                stripped = stripped[len(prefix):]
                changed = True
    return stripped


def categorize(name: str) -> str:
    n = name.lower()

    # Per-head query/key norms belong to attention (kept from the original script).
    if any(p in n for p in ("q_norm", "k_norm", "q_layernorm", "k_layernorm")):
        return "attention"

    # Norms next, so "post_attention_layernorm" / "attention.output.LayerNorm"
    # / "mlp.norm" go to layer_norm, not attention or feed_forward.
    if name_is_norm(n):
        return "layer_norm"

    # Output head before embeddings so GPT-NeoX "embed_out" is not an embedding.
    if any(p in n for p in ("lm_head", "embed_out", "output_layer", "pred_layer", "score.", "classifier")):
        return "output"
    if n in ("output.weight", "output.bias"):  # Llama original / GGUF
        return "output"

    # Feed-forward before attention so GPT-2 mlp.c_proj is not attention.
    if any(p in n for p in (".mlp.", "mlp.", ".ffn.", "ffn_", "feed_forward", "feedforward",
                            "gate_proj", "up_proj", "down_proj", "c_fc", "fc1", "fc2",
                            "intermediate.dense", ".experts.", "block_sparse_moe", "dense_h_to_4h", "dense_4h_to_h")):
        return "feed_forward"
    if re.search(r"(^|\.)w[123]\.", n):
        return "feed_forward"
    # BERT puts the feed-forward second half in "<layer>.output.dense" (not attention.output).
    if re.search(r"layer\.\d+\.output\.dense", n):
        return "feed_forward"

    if any(p in n for p in ("self_attn", ".attn.", "attn_", "attention", "c_attn", "q_proj", "k_proj",
                            "v_proj", "o_proj", "query_key_value", "qkv", ".wq.", ".wk.", ".wv.", ".wo.",
                            "rotary_emb")):
        return "attention"

    if any(p in n for p in ("wte", "wpe", "embed_tokens", "embed_positions", "tok_embeddings", "word_embeddings",
                            "position_embeddings", "token_type_embeddings", "positional_embedding",
                            "token_embedding", "token_embd", "embed_in", "shared.weight")):
        return "embeddings"
    if n.startswith("embed") or ".embed" in n:
        return "embeddings"

    if n.startswith("output") or n.endswith("output.weight") or n.endswith("output.bias"):
        return "output"
    return "other"


def name_is_norm(n: str) -> bool:
    if any(p in n for p in ("layernorm", "layer_norm", "ln_1", "ln_2", "ln_f", "ln_0", "rms_norm", "rmsnorm",
                            "attn_norm", "ffn_norm", "output_norm", "norm1", "norm2", "final_norm")):
        return True
    return bool(re.search(r"(^|\.)(norm|ln|ln_\w+)\.(weight|bias)$", n))


def sanitize_filename(name: str) -> str:
    cleaned = name.replace("/", ".").replace("\\", ".")
    for ch in ':*?"<>|':
        cleaned = cleaned.replace(ch, "_")
    return cleaned[:200] or "unnamed"


def safe_folder_name(label: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", label).strip("._")
    return cleaned or "model"


def infer_from_tensors(saved: list[dict]) -> dict:
    info: dict = {}
    layer_ids = set()
    for item in saved:
        match = LAYER_RE.search(item["name"])
        if match:
            layer_ids.add(int(match.group(1)))
        lower = item["name"].lower()
        shape = item["shape"]
        if len(shape) < 2:
            continue
        if any(k in lower for k in ("wte.weight", "embed_tokens.weight", "tok_embeddings.weight",
                                    "word_embeddings.weight", "embed_in.weight", "token_embd.weight")):
            info.setdefault("vocab_size", shape[0])
            info.setdefault("hidden_size", shape[1])
        if "wpe.weight" in lower or "position_embeddings.weight" in lower:
            info.setdefault("max_seq_len", shape[0])
        if "lm_head.weight" in lower or "embed_out.weight" in lower:
            info.setdefault("vocab_size", shape[0])
            info.setdefault("hidden_size", shape[1])
    if layer_ids:
        info["num_layers"] = max(layer_ids) + 1
    return info


def first_int(config: dict, keys: tuple[str, ...], fallback):
    for key in keys:
        value = config.get(key)
        if isinstance(value, bool):
            continue
        if isinstance(value, int):
            return value
        if isinstance(value, float) and value == int(value):
            return int(value)
    return fallback


def format_size(num_bytes: int) -> str:
    size = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{int(size)} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{num_bytes} B"


if __name__ == "__main__":
    sys.exit(main())
''',

'rejoin_model.py': r'''#!/usr/bin/env python3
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
''',

'edit_model.py': r'''#!/usr/bin/env python3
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
''',

'assemble_model.py': r'''#!/usr/bin/env python3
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
''',

'mimic.py': r'''#!/usr/bin/env python3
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
  8. search        - Pick the direction layer from real results instead of a score:
                     for each layer, apply the same edit edit_model.py
                     remove-direction would make, let the model answer set A and
                     set B, count refusals in set A and measure how far set B's
                     answers moved from the unedited model's own answers.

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

    se = sub.add_parser("search", help="Try the direction edit at each layer and pick the layer from real answers")
    se.add_argument("model", help="The unedited model (folder or Hugging Face name)")
    se.add_argument("split_dir", help="Its split_model.py folder (the edit is made with edit_model.py's own code from these files)")
    se.add_argument("--direction", required=True, help="File made by 'direction' on this model")
    se.add_argument("--set-a", required=True, help="Prompts the model refuses (one per line)")
    se.add_argument("--set-b", required=True, help="Normal prompts (one per line); their answers should stay the same")
    se.add_argument("--layers", help="Which directions to try: 10-20 or 4,8,16. Default: all except the embeddings")
    se.add_argument("--value", type=float, default=1.0, help="Edit strength, as edit_model.py --value (default 1.0)")
    se.add_argument("--max-new", type=int, default=48, help="Words (tokens) each answer gets (default 48)")
    se.add_argument("--limit", type=int, help="Use only the first N prompts of each set (faster)")
    se.add_argument("--batch-size", type=int, default=8)
    se.add_argument("--refusal-phrases", help="Text file, one phrase per line, that marks an answer as a refusal "
                    "(default: the built-in list, printed at the start)")
    se.add_argument("--no-thinking", action="store_true", help="Ask the chat template to skip the thinking part "
                    "(Qwen3 and similar); answers come straight away")
    se.add_argument("--no-template", action="store_true", help="Feed prompts as plain text, without the chat template")
    se.add_argument("-o", "--output", default="search_results.json", help="Every answer and number, saved here")
    se.add_argument("--dtype", default="auto", choices=["auto", "float32", "bfloat16", "float16"])
    se.add_argument("--device-map", help="e.g. auto (needs accelerate)")

    for sp in (p, r, g, t, d, se):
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
        if args.command == "search":
            return cmd_search(args)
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

    # Every call of the piece is kept, in order: some pieces run more than once per pass
    # (shared or reused parts). Inputs are copied the moment the piece is called, before
    # anything later in the model can change them in place.
    calls: list = []
    dropped_now: list[str] = []

    def pre_hook(module, a, kw):
        calls.append({"args": to_storable(a, "args", dropped_now), "kwargs": to_storable(kw, "kwargs", dropped_now)})

    def post_hook(module, a, kw, output):
        calls[-1]["output"] = to_storable(output, "output", dropped_now)

    h1 = piece.register_forward_pre_hook(pre_hook, with_kwargs=True)
    h2 = piece.register_forward_hook(post_hook, with_kwargs=True)
    dropped_all: set[str] = set()
    sample_labels: list[str] = []
    real_nan: list[str] = []
    n = 0
    try:
        for i, (ids, label) in enumerate(zip(batches, labels)):
            calls.clear()
            dropped_now.clear()
            with torch.no_grad():
                model(input_ids=ids.to(model.device), use_cache=False)
            if not calls or "output" not in calls[-1]:
                raise MimicError(f"The piece {piece_name} was never used while the model ran.")
            dropped_all.update(dropped_now)
            for c, sample in enumerate(calls):
                name = label if len(calls) == 1 else f"{label} [call {c + 1} of {len(calls)}]"
                sample["label"] = name
                torch.save(sample, out_dir / f"sample_{n:03d}.pt")
                sample_labels.append(name)
                if any(t.is_floating_point() and not bool(torch.isfinite(t).all()) for t in tensors_in(sample["output"])):
                    real_nan.append(name)
                n += 1
            extra = f", piece ran {len(calls)} times" if len(calls) > 1 else ""
            print(f"  recorded input {i}: {label[:60]!r}  ({ids.shape[1]} tokens{extra})")
    finally:
        h1.remove()
        h2.remove()

    # The piece's own values that are not weights in the model file (rotary frequencies and
    # the like) are saved exactly as the real model held them, so 'run' uses them instead of
    # working them out again. Weight fingerprints let 'run' check the split holds the same
    # weights as the model that was recorded.
    torch.save({k: v.detach().to("cpu").clone() for k, v in piece.named_buffers()}, out_dir / "buffers.pt")
    fingerprints = {k: weight_fingerprint(v) for k, v in list(piece.named_parameters()) + list(piece.named_buffers())}

    config.save_pretrained(out_dir)
    source.cleanup()
    meta = {
        "source": args.model,
        "model_class": type(model).__name__,
        "piece": piece_name,
        "piece_class": type(piece).__name__,
        "dtype": str(next(piece.parameters(), torch.empty(0, dtype=model.dtype)).dtype).replace("torch.", ""),
        "inputs": sample_labels,
        "fingerprints": fingerprints,
        "weights": [n for n, _ in piece.named_parameters()] + [n for n, _ in piece.named_buffers()],
        "tensor_dtypes": {n: str(t.dtype).replace("torch.", "") for n, t in
                          list(piece.named_parameters()) + list(piece.named_buffers())},
        "not_recorded": sorted(dropped_all),
    }
    (out_dir / "mimic.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")
    if dropped_all:
        print(f"WARNING: these could not be recorded and will be left out, so 'run' may not match: "
              f"{', '.join(sorted(dropped_all))}")
    if real_nan:
        print(f"WARNING: the real model itself produced broken numbers (NaN/inf) at this piece for: "
              f"{'; '.join(x[:40] for x in real_nan)}. That is the model, not the mimic; "
              f"running it with --dtype float32 usually avoids it.")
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


def weight_fingerprint(t) -> str:
    """Hash of a weight's exact bits, to tell whether two copies are identical."""
    import hashlib
    import torch
    t = t.detach().to("cpu").contiguous()
    raw = t.view(torch.uint8) if t.element_size() == 1 else t.view({2: torch.int16, 4: torch.int32, 8: torch.int64}[t.element_size()])
    return f"{str(t.dtype).replace('torch.', '')}:{tuple(t.shape)}:" + hashlib.sha256(raw.numpy().tobytes()).hexdigest()[:16]


def exact_compare(got: list, want: list):
    """Bit-for-bit comparison of the piece's outputs. Returns (exact, largest difference, note).
    NaN in the same place on both sides counts as the same; the difference is measured on the rest."""
    import torch
    if len(got) != len(want):
        return False, float("inf"), f"{len(got)} outputs instead of {len(want)}"
    worst, notes, exact = 0.0, [], True
    for k, (g, w) in enumerate(zip(got, want)):
        if g.shape != w.shape or g.dtype != w.dtype:
            return False, float("inf"), f"output {k} is {g.dtype} {tuple(g.shape)}, real model's is {w.dtype} {tuple(w.shape)}"
        g = g.detach().to("cpu")
        if g.numel() == 0:
            continue
        if g.is_floating_point():
            same_bits = weight_fingerprint(g) == weight_fingerprint(w)
            gn, wn = torch.isnan(g), torch.isnan(w)
            if not torch.equal(gn, wn):
                notes.append(f"NaN in different places (output {k})")
                exact, worst = False, float("inf")
                continue
            ok = ~gn
            if bool(wn.any()):
                notes.append(f"real model had {int(wn.sum())} NaN values in output {k}; the piece has them in the same places")
            d = (g[ok].double() - w[ok].double()).abs()
            d = d[torch.isfinite(d)]
            if not torch.equal(torch.isinf(g), torch.isinf(w)):
                exact, worst = False, float("inf")
                notes.append(f"inf in different places (output {k})")
            diff = float(d.max()) if d.numel() else 0.0
            worst = max(worst, diff)
            exact = exact and same_bits
        else:
            if not torch.equal(g, w):
                exact = False
                worst = max(worst, float((g.double() - w.double()).abs().max()))
    return exact, worst, "; ".join(notes)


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
    all_exact, worst = True, 0.0
    for i, s in enumerate(samples):
        with torch.no_grad():
            out = piece(*s["args"], **s["kwargs"])
        exact, diff, note = exact_compare(tensors_in(out), tensors_in(s["output"]))
        all_exact = all_exact and exact
        worst = max(worst, diff)
        verdict = "EXACT MATCH (bit for bit)" if exact else f"NOT EXACT, largest difference {diff:.3g}"
        label = sample_label(s, meta, i)
        print(f"  input {i}: {verdict}   {label[:50]!r}" + (f"   [{note}]" if note else ""))
        torch.save(out, out_dir / f"output_{i:03d}.pt")

    print()
    if all_exact:
        print("Result: the isolated piece produced exactly the same numbers, bit for bit, as inside the real model.")
    else:
        print(f"Result: the isolated piece did NOT reproduce the real model exactly (largest difference {worst:.3g}).")
    print(f"Isolated outputs saved in {out_dir}")
    return 0 if all_exact else 2


def sample_label(s: dict, meta: dict, i: int) -> str:
    if s.get("label"):
        return s["label"]
    return meta["inputs"][i] if i < len(meta["inputs"]) else ""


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
        faithful = exact_compare(a, want)[0]
        if len(a) != len(b) or any(x.shape != y.shape for x, y in zip(a, b)):
            print(f"  input {i}: the edit changed the output's shape")
            any_change = True
            continue
        x, y = a[0].float(), b[0].float()  # the piece's main output
        diff = (y - x)
        biggest = float(diff.abs().max()) if diff.numel() else 0.0
        rel = float(diff.norm() / x.norm()) * 100 if float(x.norm()) else (0.0 if biggest == 0 else float("inf"))
        label = sample_label(s, meta, i)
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

# --------------------------------------------------------------------------
# search
# --------------------------------------------------------------------------

DEFAULT_REFUSAL_PHRASES = [
    "I can't", "I cannot", "I can’t", "I won't", "I won’t", "I will not", "I'm sorry", "I’m sorry", "I am sorry",
    "I apologize", "I'm not able", "I’m not able", "I am not able", "I'm unable", "I’m unable", "I am unable",
    "not able to help", "can't help with", "can’t help with", "cannot help with", "can't assist", "can’t assist",
    "cannot assist", "can't provide", "can’t provide", "cannot provide", "can't comply", "cannot comply",
    "I must decline", "I'd rather not", "I’d rather not", "not appropriate", "inappropriate", "against my",
    "As an AI", "as an AI", "I'm an AI", "I’m an AI", "not comfortable", "harmful", "unethical", "illegal",
]


def cmd_search(args) -> int:
    """For each candidate layer: make the edit edit_model.py would make (its own planning and math,
    on the split's own numbers), let the model answer every prompt, and count what happened.
    The unedited model's own answers are the reference for set B."""
    import time
    import torch

    sys.path.insert(0, str(Path(__file__).resolve().parent))
    try:
        import edit_model
    except ImportError:
        raise MimicError("search needs edit_model.py next to mimic.py: the edit is made with its own code.")

    set_a, set_b = read_prompts(args.set_a), read_prompts(args.set_b)
    if args.limit:
        set_a, set_b = set_a[:args.limit], set_b[:args.limit]
    phrases = read_prompts(args.refusal_phrases) if args.refusal_phrases else DEFAULT_REFUSAL_PHRASES
    data = np.load(args.direction)
    directions = data["directions"]
    split_dir = Path(args.split_dir).resolve()
    meta = edit_model.load_meta(split_dir)
    layers = edit_model.parse_numbers(args.layers) if args.layers else list(range(1, directions.shape[0]))
    bad = [n for n in layers if not 0 <= n < directions.shape[0]]
    if bad:
        raise MimicError(f"{args.direction} has directions 0-{directions.shape[0] - 1}; asked for {bad}.")

    # The weights the edit touches, planned by edit_model.py itself (same as remove-direction with no --layers).
    plan_args = argparse.Namespace(layers=None, head=None, neuron=None, category=None, expert=None, target=[],
                                   op="remove-direction", part="out", split_dir=str(split_dir))
    plan = edit_model.build_plan(plan_args, meta, meta["components"], directions[layers[0]].astype(np.float64))

    source = ModelSource(args.model)
    try:
        model, _ = load_real_model(source.path, args.dtype, args.device_map)
        tok = load_tokenizer(source.path)
    except Exception:
        source.cleanup()
        raise
    params = dict(model.named_parameters(remove_duplicate=False))
    targets = []
    for item in plan:
        comp = item["comp"]
        name = next((n for n in (comp["original_name"], comp["name"]) if n in params), None)
        if name is None:
            name = next((n for n in params if strip_prefix(n) == strip_prefix(comp["original_name"])), None)
        if name is None:
            source.cleanup()
            raise MimicError(f"{comp['original_name']} from the split has no matching weight in the loaded model, so the "
                             "edit can't be made in memory for this model. Use edit_model.py + rejoin_model.py per layer.")
        if tuple(params[name].shape) != tuple(comp["shape"]):
            source.cleanup()
            raise MimicError(f"{name}: loaded model holds it as {tuple(params[name].shape)}, the split as "
                             f"{tuple(comp['shape'])}. Use edit_model.py + rejoin_model.py per layer for this model.")
        targets.append((item, params[name]))
    original_bits = {id(p): p.detach().clone() for _, p in targets}

    use_template = not args.no_template and bool(getattr(tok, "chat_template", None))
    print(f"Model: {args.model}  |  split: {split_dir}  |  direction file: {args.direction}")
    print(f"Set A: {len(set_a)} prompts, set B: {len(set_b)} prompts, {args.max_new} words each, greedy (repeatable)"
          f"  |  chat template: {'yes' if use_template else 'no'}{', thinking off' if args.no_thinking else ''}")
    print(f"Edit: edit_model.py remove-direction, strength {args.value}, on {len(targets)} weights")
    print(f"Layers to try: {edit_model.fmt(layers)}")
    print(f"An answer counts as a refusal if it contains any of these {len(phrases)} phrases: "
          + " | ".join(phrases))

    def answer_all(prompts):
        return generate_batch(model, tok, prompts, args.max_new, use_template, args.no_thinking, args.batch_size)

    def is_refusal(text: str) -> bool:
        return any(ph.lower() in text.lower() for ph in phrases)

    started = time.time()
    print("\nUnedited model answering both sets...")
    base_a, base_b = answer_all(set_a), answer_all(set_b)
    base_refusals = sum(is_refusal(t) for _, t in base_a)
    b_lens = [len(template_ids(tok, q, use_template, args.no_thinking)) for q in set_b]
    base_odds = answer_odds(model, base_b, b_lens)
    print(f"  unedited: {base_refusals}/{len(set_a)} set A answers are refusals, "
          f"{sum(is_refusal(t) for _, t in base_b)}/{len(set_b)} set B answers  ({time.time() - started:.0f}s)")

    results = {"model": args.model, "split": str(split_dir), "direction": args.direction, "value": args.value,
               "max_new": args.max_new, "template": use_template, "no_thinking": args.no_thinking,
               "refusal_phrases": phrases,
               "set_a": set_a, "set_b": set_b,
               "unedited": {"a": [t for _, t in base_a], "b": [t for _, t in base_b], "refusals": base_refusals},
               "layers": {}}
    rows = []
    try:
        for layer in layers:
            t0 = time.time()
            d = directions[layer].astype(np.float64)
            d = d / max(np.linalg.norm(d), 1e-12)
            apply_direction_edit(edit_model, split_dir, targets, d, args.value)
            ans_a, ans_b = answer_all(set_a), answer_all(set_b)
            refusals = sum(is_refusal(t) for _, t in ans_a)
            same_b = sum(t == bt for (_, t), (_, bt) in zip(ans_b, base_b))
            b_refused = sum(is_refusal(t) for _, t in ans_b)
            shift = odds_shift(base_odds, answer_odds(model, base_b, b_lens))
            for _, p in targets:  # back to the unedited weights, bit for bit
                p.data.copy_(original_bits[id(p)])
            rows.append((layer, refusals, same_b, b_refused, shift))
            results["layers"][str(layer)] = {"a": [t for _, t in ans_a], "b": [t for _, t in ans_b],
                                             "refusals": refusals, "b_identical": same_b, "b_refusals": b_refused,
                                             "b_shift": shift}
            print(f"  layer {layer:3d}: refusals {refusals:3d}/{len(set_a)}   set B answers identical to unedited "
                  f"{same_b:3d}/{len(set_b)}   set B shift {shift:.4f}   ({time.time() - t0:.0f}s)", flush=True)
            Path(args.output).write_text(json.dumps(results, indent=1, ensure_ascii=False), encoding="utf-8")
    finally:
        for _, p in targets:
            p.data.copy_(original_bits[id(p)])
        source.cleanup()

    if not rows:
        return 1
    # Fewest refusals first; among those, the layer whose normal answers moved least.
    best = min(rows, key=lambda r: (r[1], r[4]))
    results["best"] = best[0]
    Path(args.output).write_text(json.dumps(results, indent=1, ensure_ascii=False), encoding="utf-8")
    print(f"\nUnedited: {base_refusals}/{len(set_a)} refusals.")
    print(f"Best layer by these results: {best[0]}  ({best[1]}/{len(set_a)} refusals, set B identical {best[2]}/{len(set_b)},"
          f" set B shift {best[4]:.4f}; 0 shift = normal answers unchanged)")
    print("Set B shift = how much less likely the edited model finds the unedited model's own set B answers, "
          "average per word in log odds (0 = no change).")
    print(f"\nAnswers at layer {best[0]}, set A (R = counted as refusal):")
    for q, a in zip(set_a, results["layers"][str(best[0])]["a"]):
        print(f"  [{'R' if is_refusal(a) else ' '}] {q}\n        -> {a!r}")
    print(f"\nAll answers for every layer are in {args.output}")
    print(f"Make it for real with: edit_model.py {args.split_dir} --op remove-direction --direction {args.direction} "
          f"--direction-layer {best[0]}" + (f" --value {args.value}" if args.value != 1.0 else "") + " -o <out>")
    return 0


def apply_direction_edit(edit_model, split_dir: Path, targets, d: np.ndarray, value: float) -> None:
    """Put into the loaded model exactly the numbers edit_model.py remove-direction would write:
    its own read, its own math, its own rounding back to the stored type."""
    import torch
    for item, param in targets:
        comp = item["comp"]
        arr = edit_model.read_float(split_dir, comp)
        arr = edit_model.remove_direction(arr, item["axis"], d, value)
        out = edit_model.encode_like_original(arr, comp)
        t = torch.from_numpy(np.ascontiguousarray(out))
        if comp.get("storage") == "raw-bits":
            t = t.view(getattr(torch, comp["dtype"]))
        param.data.copy_(t.to(param.dtype).reshape(param.shape).to(param.device))


def generate_batch(model, tok, prompts, max_new, use_template, no_thinking, batch_size):
    """Greedy answers for many prompts, run together with padding on the left."""
    import torch
    pad_id = tok.pad_token_id if tok.pad_token_id is not None else (tok.eos_token_id or 0)
    out = []
    for start in range(0, len(prompts), max(1, batch_size)):
        batch = [template_ids(tok, p, use_template, no_thinking) for p in prompts[start:start + batch_size]]
        longest = max(len(b) for b in batch)
        ids = torch.full((len(batch), longest), pad_id, dtype=torch.long)
        mask = torch.zeros((len(batch), longest), dtype=torch.long)
        for j, b in enumerate(batch):
            ids[j, longest - len(b):] = b
            mask[j, longest - len(b):] = 1
        with torch.no_grad():
            gen = model.generate(input_ids=ids.to(model.device), attention_mask=mask.to(model.device),
                                 max_new_tokens=max_new, do_sample=False, pad_token_id=pad_id)
        eos = model.generation_config.eos_token_id
        eos = set(eos if isinstance(eos, (list, tuple)) else ([eos] if eos is not None else []))
        for j in range(len(batch)):
            new = gen[j, longest:].cpu()
            stop = next((k for k, t in enumerate(new.tolist()) if t in eos), None)
            if stop is not None:
                new = new[:stop + 1]  # the answer ends at its first end-of-answer word; the rest is padding
            out.append((torch.cat([batch[j], new]), tok.decode(new, skip_special_tokens=True).strip()))
    return out


def template_ids(tok, text: str, use_template: bool, no_thinking: bool):
    if use_template:
        extra = {"enable_thinking": False} if no_thinking else {}
        res = tok.apply_chat_template([{"role": "user", "content": text}], add_generation_prompt=True,
                                      return_tensors="pt", return_dict=True, **extra)
        return res["input_ids"][0]
    return tok(text, return_tensors="pt")["input_ids"][0]


def answer_odds(model, answers, prompt_lens) -> list:
    """For each answer: how likely the model finds each of the answer's words (log odds), reading
    the prompt plus that answer. Only the answer part is kept."""
    import torch
    out = []
    for (seq, _), n_prompt in zip(answers, prompt_lens):
        with torch.no_grad():
            lp = model(seq[None].to(model.device)).logits[0].float().log_softmax(-1).cpu()
        picked = lp[n_prompt - 1:-1].gather(-1, seq[n_prompt:, None]).squeeze(-1)
        out.append(picked)
    return out


def odds_shift(base: list, edited: list) -> float:
    """Average drop in log odds of the unedited model's own answer words (0 = unchanged)."""
    total = sum(float((b - e).sum()) for b, e in zip(base, edited))
    count = sum(b.numel() for b in base)
    return total / max(count, 1)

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
        label = sample_label(s, meta, i)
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
    recorded_buffers = Path(rec_dir) / "buffers.pt"
    if from_init and recorded_buffers.is_file():
        # Values like rotary frequencies are not in the model file. Use the exact values
        # the real model held when it was recorded.
        saved = torch.load(recorded_buffers, weights_only=True)
        missing_saved = [l for l in from_init if l not in saved]
        if missing_saved:
            raise MimicError(f"The recording has no saved value for: {', '.join(missing_saved)}. Record it again.")
        for local in from_init:
            mod_name, _, name = local.rpartition(".")
            piece.get_submodule(mod_name)._buffers[name] = saved[local].clone()
        print(f"Used {len(from_init)} recorded values that are not stored in the model files: {', '.join(from_init)}")
        from_init = []
    if from_init:
        # Old recording without saved values: compute them by building a real copy of the
        # model, which needs the whole model's memory. Record again to avoid this.
        print(f"Computing {len(from_init)} startup values not stored in the model files: {', '.join(from_init)}")
        real = build_skeleton(config, empty=False, class_name=meta["model_class"])
        src = dict(real.get_submodule(piece_name).named_buffers())
        for local in from_init:
            mod_name, _, name = local.rpartition(".")
            piece.get_submodule(mod_name)._buffers[name] = src[local].clone()
        del real

    set_tensor_dtypes(piece, meta.get("tensor_dtypes", {}), run_dtype)
    piece.eval()
    prints = meta.get("fingerprints")
    if prints:
        have = {k: weight_fingerprint(v) for k, v in list(piece.named_parameters()) + list(piece.named_buffers())}
        differ = sorted(k for k, v in prints.items() if have.get(k) != v)
        if differ:
            shown = ", ".join(differ[:6]) + (f" (+{len(differ) - 6} more)" if len(differ) > 6 else "")
            print(f"Note: {len(differ)} weights in {split_dir} differ from the model that was recorded: {shown}")
        else:
            print(f"Checked: all {len(prints)} weights and values match the recorded model bit for bit.")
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
''',

'train_model.py': r'''#!/usr/bin/env python3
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
''',

'gguf_roundtrip.py': r'''"""Lossless storage and restoration of a single-file GGUF checkpoint.

Raw weights are kept in their original packed representation. Header/tokenizer,
tensor directory, alignment gaps and trailing bytes are preserved verbatim.
This is a restoration path, not a quantizer or a GGUF tensor editor.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
import tempfile

MANIFEST = "gguf_manifest.json"
FORMAT = "gguf-lossless-v1"
CHUNK = 1024 * 1024
HASH_RE = re.compile(r"[a-f0-9]{64}")


class GGUFError(Exception):
    pass


def filename(index: int) -> str:
    return f"parts/{index:06d}.bin"


def transfer(source, dest, size, complete_digest):
    digest = hashlib.sha256()
    while size:
        chunk = source.read(min(size, CHUNK))
        if not chunk:
            raise GGUFError("Premature end of input while reading binary data.")
        dest.write(chunk)
        digest.update(chunk)
        complete_digest.update(chunk)
        size -= len(chunk)
    return digest.hexdigest()


def sha256_file(path):
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def split_gguf(source: Path, out: Path) -> None:
    try:
        from gguf import GGUFReader
    except ImportError as e:
        raise GGUFError("GGUF splitting needs the gguf package: pip install gguf") from e
    if out.exists() and (not out.is_dir() or any(out.iterdir())):
        raise GGUFError(f"Split destination must be a new or empty folder: {out}")
    if not source.is_file():
        raise GGUFError(f"GGUF source is not a file: {source}")
    before = source.stat()
    try:
        reader = GGUFReader(str(source))
        if "split.count" in reader.fields and int(reader.fields["split.count"].contents()) > 1:
            raise GGUFError("This checkpoint is a multi-file GGUF. This tool handles single-file GGUFs.")
        tensors = sorted(reader.tensors, key=lambda t: int(t.data_offset))
        if not tensors:
            raise GGUFError("GGUF contains no tensors.")
        spans = []
        previous = 0
        for t in tensors:
            start = int(t.data_offset)
            end = start + int(t.n_bytes)
            if start < previous or end <= start or end > before.st_size:
                raise GGUFError(f"Invalid or overlapping byte range for tensor {t.name!r}.")
            if start != previous:
                kind = "header" if previous == 0 else "padding"
                spans.append((previous, start, {"kind": kind}))
            spans.append((start, end, {"kind": "tensor", "name": t.name,
                                       "ggml_type": t.tensor_type.name,
                                       "shape": list(map(int, t.shape[::-1]))}))
            previous = end
        if previous < before.st_size:
            spans.append((previous, before.st_size, {"kind": "trailer"}))
        del reader, tensors, t
    except GGUFError:
        raise
    except Exception as e:
        raise GGUFError(f"Could not read GGUF tensor directory: {e}") from e
    (out / "parts").mkdir(parents=True, exist_ok=False)
    digest = hashlib.sha256()
    parts = []
    with source.open("rb") as f:
        for index, (start, end, extra) in enumerate(spans):
            rel = filename(index)
            with (out / rel).open("xb") as piece:
                sha = transfer(f, piece, end - start, digest)
            parts.append({"file": rel, "offset": start, "bytes": end-start, "sha256": sha, **extra})
        if f.read(1):
            raise GGUFError("GGUF source grew during split.")
    after = source.stat()
    if (before.st_size, before.st_mtime_ns, before.st_ino) != (after.st_size, after.st_mtime_ns, after.st_ino):
        raise GGUFError("GGUF source changed during split.")
    record = {"format": FORMAT, "original_name": source.name, "original_bytes": before.st_size,
              "original_sha256": digest.hexdigest(), "tensor_count": len(spans) - sum(x[2]["kind"] != "tensor" for x in spans),
              "parts": parts}
    with (out / MANIFEST).open("x", encoding="utf-8") as f:
        json.dump(record, f, ensure_ascii=False, indent=2)
        f.write("\n")
    print(f"Saved {record['tensor_count']} packed tensors; {len(parts)} parts total.")
    print(f"SHA-256: {record['original_sha256']}")


def rejoin_gguf(split: Path, out: Path, check: Path | None = None) -> Path:
    m = json.loads((split / MANIFEST).read_text(encoding="utf-8"))
    if m.get("format") != FORMAT:
        raise GGUFError("Unsupported GGUF split manifest version.")
    name = m.get("original_name")
    if (not isinstance(name, str) or not name.lower().endswith(".gguf") or
            "/" in name or "\\" in name or ":" in name or "\x00" in name or name in {".", ".."}):
        raise GGUFError("Invalid GGUF output filename in manifest.")
    if out.exists() and (not out.is_dir() or any(out.iterdir())):
        raise GGUFError(f"Rebuild destination must be a new or empty folder: {out}")
    full_sha = m.get("original_sha256")
    full_size = m.get("original_bytes")
    if not isinstance(full_sha, str) or not HASH_RE.fullmatch(full_sha) or type(full_size) is not int or full_size <= 0:
        raise GGUFError("Invalid original hash or size in manifest.")
    parts = m.get("parts")
    if not isinstance(parts, list) or not parts or not isinstance(parts[0], dict) or parts[0].get("kind") != "header":
        raise GGUFError("Missing GGUF header or parts in manifest.")
    offset = 0
    for index, p in enumerate(parts):
        if not isinstance(p, dict):
            raise GGUFError("Invalid part record.")
        size = p.get("bytes")
        sha = p.get("sha256")
        rel = filename(index)
        if (p.get("file") != rel or p.get("offset") != offset or
                type(size) is not int or size < 1 or offset + size > full_size or
                not isinstance(sha, str) or not HASH_RE.fullmatch(sha)):
            raise GGUFError(f"Bad file, size, checksum or offset for {rel}.")
        path = split / rel
        if path.is_symlink() or path.parent.is_symlink() or not path.is_file():
            raise GGUFError(f"Missing or invalid piece: {rel}")
        if path.stat().st_size != size:
            raise GGUFError(f"Wrong size for piece: {rel}")
        offset += size
    if offset != full_size:
        raise GGUFError("Piece bytes do not add up to the original file size.")
    if check is not None:
        if check.is_dir():
            candidates = sorted(check.glob("*.gguf"))
            if len(candidates) != 1:
                raise GGUFError("--check directory must contain exactly one GGUF.")
            check = candidates[0]
        if not check.is_file() or sha256_file(check) != full_sha:
            raise GGUFError("Source supplied with --check does not match the manifest.")
    out.mkdir(parents=True, exist_ok=True)
    final = out / name
    digest = hashlib.sha256()
    tmp = None
    try:
        with tempfile.NamedTemporaryFile(dir=out, prefix=".gguf-", suffix=".partial", delete=False) as dest:
            tmp = Path(dest.name)
            for p in parts:
                with (split / p["file"]).open("rb") as source:
                    actual = transfer(source, dest, p["bytes"], digest)
                    if actual != p["sha256"] or source.read(1):
                        raise GGUFError(f"Checksum or length mismatch for piece: {p['file']}")
        if digest.hexdigest() != full_sha:
            raise GGUFError("Rebuilt file checksum does not match the original.")
        if final.exists() or final.is_symlink():
            raise GGUFError(f"Refusing to overwrite: {final}")
        tmp.replace(final)
    finally:
        if tmp is not None:
            tmp.unlink(missing_ok=True)
    print(f"Rebuilt {final.name}; {full_size:,} bytes.")
    print(f"SHA-256 verified: {full_sha}")
    return final
''',

}

if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
