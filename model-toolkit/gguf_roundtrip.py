"""Lossless storage and restoration of a single-file GGUF checkpoint.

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
