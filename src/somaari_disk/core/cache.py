"""Saved scans: a finished ScanResult as JSON Lines, streamed both ways.

Line 1 is a header object; each later line is one node in depth-first order:
[depth, name, is_dir, size, size_on_disk, mtime]. Streaming keeps memory flat for
million-node trees (no second copy of the tree as nested lists). The caller owns the
file (and gzip); this module only reads and writes text streams.
"""

from __future__ import annotations

import io
import json
from collections.abc import Iterable
from pathlib import Path
from typing import IO, Any

from .models import DirNode, Node, ScanResult, ScanWarning

FORMAT = 1
_COUNTS = ("files", "dirs", "links_skipped", "hardlinks_deduped")
_DUMP_BATCH = 2048
_DUMP_CHECK_MASK = 4095
_READ_CHUNK_BYTES = 262_144
_MAX_CACHED_NAMES = 50_000
_encode_str = getattr(json.encoder, "encode_basestring_ascii", json.dumps)
_obj_new = object.__new__


class CacheError(ValueError):
    """The saved scan is unreadable, truncated or from another format version."""


def _loads_line(scan_once: Any, line: str) -> Any:
    """Parse one JSON line via a reused C scanner, rejecting trailing non-whitespace tokens."""
    if not line or line[0] in " \t\r\n":
        line = line.lstrip()
    try:
        obj, end = scan_once(line, 0)
    except StopIteration:
        raise CacheError("invalid json") from None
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
    buf: list[str] = []
    ba = buf.append
    enc = _encode_str
    root = result.root
    ba(
        f"[0,{enc(root.name)},{1 if root.is_dir else 0},"
        f"{root.size},{root.size_on_disk},{root.mtime}]\n"
    )
    if root.children:
        # Iterative directory-frame DFS: emits files inline without per-file stack tuples.
        frames: list[tuple[list[Node], int, int]] = [(root.children, 0, 1)]
        fa = frames.append
        fpop = frames.pop
        while frames:
            children, idx, depth = fpop()
            n = len(children)
            d_prefix = f"[{depth},"
            while idx < n:
                c = children[idx]
                idx += 1
                if c.is_dir:
                    ba(f"{d_prefix}{enc(c.name)},1,{c.size},{c.size_on_disk},{c.mtime}]\n")
                    if c.children:
                        if idx < n:
                            fa((children, idx, depth))
                        children = c.children
                        idx = 0
                        n = len(children)
                        depth += 1
                        d_prefix = f"[{depth},"
                else:
                    ba(f"{d_prefix}{enc(c.name)},0,{c.size},{c.size_on_disk},{c.mtime}]\n")
                if (idx & _DUMP_CHECK_MASK) == 0 and len(buf) >= _DUMP_BATCH:
                    fp.write("".join(buf))
                    buf.clear()
            if len(buf) >= _DUMP_BATCH:
                fp.write("".join(buf))
                buf.clear()
    ba('"end"\n')  # a file without this line was cut short (crash, full disk)
    fp.write("".join(buf))


def _iter_text_chunks(fp: io.TextIOBase) -> tuple[str, Iterable[list[str]]]:
    """Return (header_line, chunk_iter) using chunked read() + split('\\n') for speed."""
    read = fp.read
    buf = read(_READ_CHUNK_BYTES)
    if not buf:
        raise CacheError("empty")
    while "\n" not in buf:
        more = read(_READ_CHUNK_BYTES)
        if not more:
            return buf, ()
        buf += more
    parts = buf.split("\n")
    header_line = parts[0]
    tail = parts.pop()
    first = parts[1:]

    def _chunks() -> Iterable[list[str]]:
        nonlocal tail
        if first:
            yield first
        while True:
            chunk = read(_READ_CHUNK_BYTES)
            if not chunk:
                if tail:
                    yield [tail]
                return
            if "\n" not in chunk:
                tail += chunk
                continue
            pieces = (tail + chunk).split("\n")
            tail = pieces.pop()
            yield pieces

    return header_line, _chunks()


def load(fp: Iterable[str]) -> tuple[ScanResult, int]:
    """Read a stream written by dump(). Returns (result, scanned_at). Raises CacheError."""
    scan_once = json.JSONDecoder().scan_once
    try:
        if isinstance(fp, io.TextIOBase):
            header_line, chunks = _iter_text_chunks(fp)
        else:
            lines = iter(fp)
            header_line = next(lines)
            chunks = (lines,)
        header = _loads_line(scan_once, header_line)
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
        new = _obj_new
        node_cls = Node
        dir_cls = DirNode
        cur_depth = -1
        parent: Node | None = None
        parent_append: Any = None
        for chunk in chunks:
            for line in chunk:
                if line == '"end"' or line == '"end"\n':
                    complete = True
                    break
                if line and line[0] == "[":
                    row, end = scan_once(line, 0)
                    n = len(line)
                    if (
                        end < n
                        and not (end == n - 1 and line[end] == "\n")
                        and not line[end:].isspace()
                    ):
                        raise CacheError("trailing data")
                else:
                    row = _loads_line(scan_once, line)
                if row == "end":
                    complete = True
                    break
                depth, name, is_dir, size, on_disk, mtime = row
                if (depth == 0) != (root is None) or depth > len(parents):
                    raise CacheError("bad tree order")
                if depth != cur_depth:
                    cur_depth = depth
                    if depth:
                        parent = parents[depth - 1]
                        assert parent.children is not None
                        parent_append = parent.children.append
                    else:
                        parent = None
                        parent_append = None
                if cache_names:
                    cached_name = names_sd(name, name)
                    if len(names) >= _MAX_CACHED_NAMES:
                        cache_names = False
                else:
                    cached_name = names_get(name, name)
                if is_dir:
                    node = new(dir_cls)
                    node.children = []
                else:
                    node = new(node_cls)
                node.name = cached_name
                node.size = size
                node.size_on_disk = on_disk
                node.mtime = mtime
                node.parent = parent
                if parent is None:
                    root = node
                else:
                    parent_append(node)
                if is_dir:
                    del parents[depth:]
                    parents_append(node)
                    cur_depth = -1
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
