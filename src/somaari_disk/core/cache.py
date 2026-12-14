"""Saved scans: a finished ScanResult as JSON Lines, streamed both ways.

Line 1 is a header object; each later line is one node in depth-first order:
[depth, name, is_dir, size, size_on_disk, mtime]. Streaming keeps memory flat for
million-node trees (no second copy of the tree as nested lists). The caller owns the
file (and gzip); this module only reads and writes text streams.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from pathlib import Path
from typing import IO, Any

from .models import Node, ScanResult, ScanWarning

FORMAT = 1
_COUNTS = ("files", "dirs", "links_skipped", "hardlinks_deduped")
_DUMP_BATCH = 2048
_READ_CHUNK_BYTES = 262_144
_MAX_CACHED_NAMES = 50_000
_encode_str = getattr(json.encoder, "encode_basestring_ascii", json.dumps)


class CacheError(ValueError):
    """The saved scan is unreadable, truncated or from another format version."""


def _loads_line(raw_decode: Any, line: str) -> Any:
    """Parse one JSON line via a reused decoder, rejecting trailing non-whitespace tokens."""
    if not line or line[0] in " \t\r\n":
        line = line.lstrip()
    obj, end = raw_decode(line)
    n = len(line)
    if end < n and not (end == n - 1 and line[end] == "\n") and not line[end:].isspace():
        raise CacheError("trailing data")
    return obj


def dump(result: ScanResult, fp: IO[str], scanned_at: int) -> None:
    """Write result to a text stream. ASCII escaping keeps non-UTF-8 names (surrogates) safe."""
    header = {
        "format": FORMAT,
        "root_path": list(result.root_path.parts),
        "scanned_at": scanned_at,
        "elapsed": result.elapsed,
        "warnings": [[w.kind, list(w.path), w.message] for w in result.warnings],
        **{k: getattr(result, k) for k in _COUNTS},
    }
    fp.write(json.dumps(header, separators=(",", ":")) + "\n")
    stack: list[tuple[Node, int]] = [(result.root, 0)]
    stack_append = stack.append
    stack_pop = stack.pop
    buf: list[str] = []
    buf_append = buf.append
    enc = _encode_str
    while stack:
        node, depth = stack_pop()
        buf_append(
            f"[{depth},{enc(node.name)},{1 if node.is_dir else 0},"
            f"{node.size},{node.size_on_disk},{node.mtime}]\n"
        )
        if len(buf) >= _DUMP_BATCH:
            fp.write("".join(buf))
            buf.clear()
        if node.children:
            d1 = depth + 1
            for c in reversed(node.children):
                stack_append((c, d1))
    buf_append('"end"\n')  # a file without this line was cut short (crash, full disk)
    fp.write("".join(buf))


def load(fp: Iterable[str]) -> tuple[ScanResult, int]:
    """Read a stream written by dump(). Returns (result, scanned_at). Raises CacheError."""
    lines = iter(fp)
    raw_decode = json.JSONDecoder().raw_decode
    try:
        header = _loads_line(raw_decode, next(lines))
        if not isinstance(header, dict) or header.get("format") != FORMAT:
            raise CacheError("unknown format")
        parents: list[Node] = []  # parents[d] = latest dir at depth d
        parents_append = parents.append
        names: dict[str, str] = {}  # share repeated names, capped to bound temporary RAM
        names_sd = names.setdefault
        names_get = names.get
        cache_names = True
        root: Node | None = None
        complete = False
        readlines = getattr(fp, "readlines", None)
        chunks: Iterable[Iterable[str]] = (
            iter(lambda: readlines(_READ_CHUNK_BYTES), []) if readlines is not None else (lines,)
        )
        for chunk in chunks:
            for line in chunk:
                if line == '"end"\n':
                    complete = True
                    break
                if line and line[0] not in " \t\r\n":
                    row, end = raw_decode(line)
                    n = len(line)
                    if (
                        end < n
                        and not (end == n - 1 and line[end] == "\n")
                        and not line[end:].isspace()
                    ):
                        raise CacheError("trailing data")
                else:
                    row = _loads_line(raw_decode, line)
                if row == "end":
                    complete = True
                    break
                depth, name, is_dir, size, on_disk, mtime = row
                if (depth == 0) != (root is None) or depth > len(parents):
                    raise CacheError("bad tree order")
                parent = parents[depth - 1] if depth else None
                if cache_names:
                    cached_name = names_sd(name, name)
                    if len(names) >= _MAX_CACHED_NAMES:
                        cache_names = False
                else:
                    cached_name = names_get(name, name)
                node = Node(cached_name, bool(is_dir), size, on_disk, mtime, parent)
                if parent is None:
                    root = node
                else:
                    assert parent.children is not None
                    parent.children.append(node)
                if is_dir:
                    del parents[depth:]
                    parents_append(node)
            if complete:
                break
        if root is None or not complete:
            raise CacheError("truncated")
        result = ScanResult(
            root,
            Path(*header["root_path"]),
            [ScanWarning(k, tuple(p), m) for k, p, m in header["warnings"]],
            elapsed=float(header["elapsed"]),
            **{k: int(header[k]) for k in _COUNTS},
        )
        return result, int(header["scanned_at"])
    except CacheError:
        raise
    except (StopIteration, ValueError, TypeError, KeyError, IndexError, AttributeError) as e:
        raise CacheError(str(e) or type(e).__name__) from None
