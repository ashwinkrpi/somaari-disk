# Performance Review & Improvements

Measured on Raspberry Pi 5 (ARM64, Python 3.11.2, `bench_tree(200000)` unless noted).
All items below have been implemented and verified against the test suite (`359 passed, 5 skipped`; Windows-only Win32 tests skipped on Linux).

## Summary of Measured Improvements

| Workload | Before | After | Notes |
| --- | --- | --- | --- |
| `bench --files 1000000` scan | 8.9 s *(ref)* | 7.9 s | Persistent `SimpleQueue` worker pool + capped `names` (`~150 MiB` tree RSS growth) |
| `bench --files 1000000` cache save | 6 s *(ref)* | 2.5 s | `encode_basestring_ascii` + batched writes (`14.4 MiB` compressed) |
| `bench --files 1000000` cache load | 5.5–6 s *(ref)* | 4.9 s | Reused `JSONDecoder().raw_decode` + chunked `readlines` (`320 MiB` loaded RSS) |
| `bench --files 200000` scan | 2.0 s | 1.5 s | Persistent `SimpleQueue` worker pool + capped `names` |
| `bench --files 200000` cache save | 1.6 s | 0.5 s | `encode_basestring_ascii` + batched writes (`2048` lines) |
| `bench --files 200000` cache load | 1.1 s | 0.8–1.0 s | Reused `JSONDecoder().raw_decode` + chunked `readlines(262144)` |
| `bench --files 200000` post-load RSS | 91 MiB | 79 MiB | Capped `names` dict (`50,000` entries) |
| `top_children(50k, n=100)` | 26.81 ms | 14.55 ms | `heapq.nlargest` + subtracted sums |
| `_problems(20k warnings)` | 5.07 ms/call | 0.0006 ms/call | Incremental warning cache per `ScanResult` |
| `LinuxPlatform.list_all_volumes()` poll | 139.4 ms | 1.64 ms | Procfs fingerprint cache (`/proc/partitions`, `/proc/self/mountinfo`) |

---

## 1. Scan Cache Serialization & Loading (`src/somaari_disk/core/cache.py`)

- **`cache.dump()` per-node `json.dumps` & per-line `fp.write()`** — **Done**
  - **Finding:** Calling `json.dumps(row, separators=(",", ":"))` per node instantiated a new `JSONEncoder` on every row (~62% of dump time under `cProfile`) and wrote one line at a time through `TextIOWrapper` / `gzip.GzipFile`.
  - **Change:** Format fixed 6-element rows directly using `json.encoder.encode_basestring_ascii` (preserving lone-surrogate ASCII escaping) and flush in batches of `2048` lines.
  - **Result:** `bench --files 200000` save dropped from **1.6 s to 0.5 s**.

- **`cache.load()` per-line `json.loads()` & unbounded `names` dict** — **Done**
  - **Finding:** Calling `json.loads(line)` per row (~59% of load time under `cProfile`) re-entered `JSONDecoder.decode()` with regex whitespace checks twice per line, and `names` stored every unique filename.
  - **Change:** Reuse one `json.JSONDecoder().raw_decode` via `_loads_line()` (rejecting trailing non-whitespace tokens), read in `262144`-byte chunks via `readlines()` when available, and cap `names` at `50,000` entries.
  - **Result:** `bench --files 200000` load improved from **1.1 s to 0.8–1.0 s** and post-load RSS dropped from **91 MiB to 79 MiB**.

## 2. Directory Scanner (`src/somaari_disk/core/scanner.py`)

- **`ThreadPoolExecutor` + `wait(..., FIRST_COMPLETED)` overhead** — **Done**
  - **Finding:** Submitting a `Future` per directory and calling `concurrent.futures.wait()` in the inner loop spent ~42% of profiled time in lock/waiter coordination and allocated `Future`/`Condition`/`Event` objects per folder.
  - **Change:** Replaced `ThreadPoolExecutor` + `wait()` with persistent daemon worker threads communicating via `queue.SimpleQueue` (`work_q` / `done_q`), preserving the `in_flight = workers * 2` depth-first stack, immediate `cancel()` wake-up, and non-blocking shutdown on cancel / volume loss.
  - **Result:** `bench --files 200000` scan dropped from **2.0 s to 1.5 s**.

- **Unbounded `names` deduplication dict** — **Done**
  - **Finding:** `names` retained every distinct filename for the full scan duration. (Per-directory `path / name` `Path` construction is retained at the `Platform.scandir(Path)` boundary so `FakePlatform` and test doubles continue receiving `Path` objects.)
  - **Change:** Capped `names` at `50,000` entries while still deduplicating repeated names.

## 3. Tree Queries & JS Bridge (`src/somaari_disk/core/tree.py`, `src/somaari_disk/api/bridge.py`)

- **`top_children()` full sort instead of top-$N$ selection (`core/tree.py`)** — **Done**
  - **Finding:** `sorted(node.children or (), ...)` sorted all $K$ children even when `limit` was 100 (main list) or 10 (side panel).
  - **Change:** Use `heapq.nlargest(n, children, key=attrgetter(by))` when `n < len(children)` and compute `RollUp` totals by subtracting top sums from total child sums.
  - **Result:** `top_children(50k, n=100)` dropped from **26.81 ms to 14.55 ms**.

- **Redundant `list_volumes()` calls in `Api.scan()` and `Api.get_usage()` (`api/bridge.py`)** — **Done**
  - **Finding:** Both `scan()` and `get_usage()` called `_resolve(location)` and immediately called `list_volumes()` a second time.
  - **Change:** Replaced `_resolve()` with `_resolve_with_volume()`, querying `list_volumes()` once per `scan()` or `get_usage()` call.

- **Uncoalesced cache re-saves in `Api._save_later()` (`api/bridge.py`)** — **Done**
  - **Finding:** Deleting $N$ selected items called `move_to_trash()` $N$ times and spawned $N$ threads that each re-dumped and gzipped the entire scan tree behind `ScanStore._lock`.
  - **Change:** Added `_save_seq` / `_save_pending` coalescing via `_flush_saves()` so concurrent/rapid mutations trigger at most one trailing re-save instead of $N$ redundant dumps.

- **Rebuilding `_problems` & `_holds_other_drive` maps and walking `path_segments` per child (`api/bridge.py`)** — **Done**
  - **Finding:** `_problems()` copied `result.warnings` and rebuilt the full dict on every `get_children()` and `get_details()`, `_holds_other_drive()` linearly scanned all warnings, and `get_children()` walked `path_segments(c)` to root for up to 500 children.
  - **Change:** Added `_sync_warnings()` to incrementally index `PROBLEMS` and `other_filesystem` warnings per `ScanResult`, and computed `parent_segs = path_segments(node)` once in `get_children()` to build `(*parent_segs, c.name)` directly.
  - **Result:** Cached `_problems(20k warnings)` dropped from **5.07 ms/call to 0.0006 ms/call**.

- **Unused OS metadata syscalls in `Api.get_details()` for folders & trash pre-checks (`api/bridge.py`, `ui/app.js`)** — **Done**
  - **Finding:** `get_details()` always called `is_hidden()`, `owner_and_perms()`, and `created()`, even when callers only needed `path` and `trash_blocked`.
  - **Change:** Added `include_fs_meta: bool = True` to `Api.get_details()` and passed `false` from `ui/app.js` when `item.is_dir` in `renderSide()` and during `trashItem()` / `trashItems()` pre-checks.

## 4. Platform Volume Probing (`src/somaari_disk/platform/linux.py`, `src/somaari_disk/platform/windows.py`)

- **Polling `lsblk` every 3 seconds in `LinuxPlatform` (`platform/linux.py`)** — **Done**
  - **Finding:** Spawning `lsblk -J -b -o ...` took ~149.6 ms per call and ran every 3 s while visible.
  - **Change:** Added `_lsblk_fingerprint()` reading `/proc/partitions` and `/proc/self/mountinfo` and cached `(text, parsed_devices)` on `LinuxPlatform` up to `LSBLK_CACHE_TTL` (30 s), invalidating on `mount()`.
  - **Result:** Subsequent `LinuxPlatform.list_all_volumes()` polls dropped from **139.4 ms to 1.64 ms**.

- **Windows `owner_and_perms()` volume query & per-file `os.lstat` (`platform/windows.py`)** — **Done (volume query cached; `os.lstat` kept by design)**
  - **Change:** Cached per-anchor `FILE_READ_ONLY_VOLUME` status on `WindowsPlatform` (`_is_volume_read_only()` with 5 s TTL) so repeated file selections don't spawn a `_timed(_query_volume)` thread each time; `include_fs_meta=false` also skips `owner_and_perms()` on folder refreshes and trash pre-checks. Per-file `os.lstat` in `_entry()` remains intentional for hard-link dedup per `docs/DECISIONS.md`.

## 5. UI Rendering & Startup IPC (`src/somaari_disk/ui/app.js`)

- **`icon(name)` re-invoking the HTML parser (`ui/app.js`)** — **Done**
  - **Change:** Cached parsed `<svg>` elements per icon name in `iconCache` and returned `svg.cloneNode(true)`.

- **Full list DOM teardown & side-panel re-fetches on live scan refresh (`ui/app.js`)** — **Done**
  - **Change:** Added `updateRow()` to patch existing `<li>` row nodes in place by `name` when staying in the same folder, skipped `rows.replaceChildren()` when DOM order is unchanged, skipped `renderBreadcrumb()` on same-folder refreshes, and skipped `renderSide()` re-fetches when the inspected item's `size`, `child_count`, `problem`, and `partial` state have not changed.

- **Selection `querySelectorAll` sweeps (`ui/app.js`)** — **Done**
  - **Change:** Replaced repeated `querySelectorAll("button.row")` loops in `applySelection()` and `tabbableRow()` with `rowMap` (`name -> button`), `rowList`, and `currentTabbable` tracking so selection and roving-tabindex updates are $O(1)$.

- **Sequential startup IPC (`ui/app.js`)** — **Done**
  - **Change:** Updated `start()` to run `call("get_prefs")` and `loadVolumes()` concurrently via `Promise.all` (applying theme immediately once prefs resolve).

## 6. Follow-Up Review & Memory/DOM Improvements

- **Smaller `Node` slot layout (`src/somaari_disk/core/models.py`)** — **Done**
  - **Finding:** `Node` stored `is_dir` and `children` slots on every file (`~90%` of the tree), placing every node in a `96 B` pymalloc bucket (`88 B` `sys.getsizeof`).
  - **Change:** Split directory storage into `DirNode(Node)` (`80 B`) with `Node` holding 5 slots (`72 B`, `80 B` pymalloc bucket) and class-level `is_dir`/`children` defaults.
  - **Result:** `bench --files 200000` scan RSS growth dropped from **30 MiB to 27 MiB** and post-load RSS dropped from **79 MiB to 76 MiB** (~16 MiB saved per 1M nodes).

- **Stale `ScanResult` retention & duplicate warning count (`src/somaari_disk/api/bridge.py`)** — **Done**
  - **Finding:** `Api._warn_result` kept a strong reference to the previous `ScanResult` tree when starting a new scan or shutting down, and `_run_scan()` computed `_warning_counts(result)` twice.
  - **Change:** Added `_clear_warnings()` called on `scan()` and `shutdown()` (also clearing `_result`/`_scanner`/`_thread` on shutdown), and reused the computed `warning_counts` in `_run_scan()`.

- **Cached unmounted volume parsing & fast `_info` (`src/somaari_disk/platform/linux.py`, `src/somaari_disk/platform/local.py`)** — **Done**
  - **Finding:** `LinuxPlatform.list_all_volumes()` re-ran `unmounted_from_lsblk(text)` (`json.loads`) on every 3 s `VolumeWatcher` poll even on cache hits, and `LocalPlatform._info()` ran `getattr(s, "st_file_attributes", 0)` (raising/catching `AttributeError` in C) and `stat.S_IS*` calls on every file.
  - **Change:** Cached `(devices, unmounted_tuple)` once per `lsblk` refresh (filtering `SKIP_FS` before sorting in `build_volumes()`), and specialized `LocalPlatform._info()` using bitmask `st_mode` checks and module-level `os.stat_result` capability flags.

- **Tree, cache, and UI refresh polish (`src/somaari_disk/core/tree.py`, `src/somaari_disk/core/cache.py`, `src/somaari_disk/api/scan_store.py`, `src/somaari_disk/core/scanner.py`, `src/somaari_disk/ui/app.js`)** — **Done**
  - **Change:** Single-pass `_sum_sizes()` in `top_children()`, `\ufffd` fast-exit in `_child()`, `io.BufferedReader(262_144)` around `GzipFile` in `ScanStore.load()`, inlined fast-path decoding and non-generator DFS stack push in `cache.py`, `setdefault`/`get` name caching in `scanner.py`/`cache.py`, and in-place patching in `ui/app.js` for the "Other" roll-up row (`getRestRow`), `#location` select options, `#notice` banner, unchanged `aria-label` attributes, and $O(1)$ `childByName()`.
