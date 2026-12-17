#!/usr/bin/env python3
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
