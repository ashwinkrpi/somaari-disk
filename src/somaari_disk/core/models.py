"""Scan data models. Sizes are int bytes, times are UTC epoch seconds."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

from ..platform.base import Permissions, Volume

__all__ = [
    "DirNode",
    "Node",
    "Permissions",
    "RollUp",
    "ScanProgress",
    "ScanResult",
    "ScanWarning",
    "Volume",
]


class Node:
    """One file or folder. Slots keep the tree compact; DirNode adds a children list."""

    __slots__ = ("name", "size", "size_on_disk", "mtime", "parent")
    is_dir = False
    children: list[Node] | None = None

    def __new__(
        cls,
        name: str,
        is_dir: bool = False,
        size: int = 0,
        size_on_disk: int = 0,
        mtime: int = 0,
        parent: Node | None = None,
    ) -> Node:
        if is_dir:
            self = object.__new__(DirNode if cls is Node else cls)
            self.children = []
        else:
            self = object.__new__(cls)
        self.name = name
        self.size = size
        self.size_on_disk = size_on_disk
        self.mtime = mtime
        self.parent = parent
        return self

    @property
    def child_count(self) -> int:
        return len(self.children) if self.children else 0

    def __repr__(self) -> str:
        return f"Node({self.name!r}, dir={self.is_dir}, size={self.size})"


class DirNode(Node):
    """Directory node with a children list."""

    __slots__ = ("children",)
    is_dir = True


@dataclass(frozen=True, slots=True)
class ScanWarning:
    kind: str  # "permission" | "vanished" | "error" | "other_filesystem" | "volume_lost"
    path: tuple[str, ...]  # segments relative to the scan root
    message: str = ""


@dataclass(frozen=True, slots=True)
class ScanProgress:
    files: int
    dirs: int
    size: int
    warnings: int
    elapsed: float  # seconds


@dataclass(frozen=True, slots=True)
class RollUp:
    """The "Other (N items)" tail of a folder's children."""

    count: int
    size: int
    size_on_disk: int


@dataclass(slots=True)
class ScanResult:
    root: Node
    root_path: Path
    warnings: list[ScanWarning] = field(default_factory=list)
    cancelled: bool = False
    volume_lost: bool = False  # device unplugged/unmounted mid-scan: results are partial
    files: int = 0
    dirs: int = 0
    links_skipped: int = 0
    hardlinks_deduped: int = 0
    elapsed: float = 0.0
