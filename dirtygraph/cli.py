"""DirtyGraph command-line interface.

A single Typer app wiring the core engine into commands:

* ``init``     — load an existing graph (graphify JSON / code-review-graph SQLite),
                 build the sidecar provenance + propagation graph, hash sources.
* ``add``      — register one derived node + its source file (manual / scripted).
* ``link``     — register a propagation edge (source dep -> dependent node).
* ``touch``    — re-hash one path and, if it changed, mark its dirty closure.
* ``scan``     — re-hash the whole tree, mark every dirty closure (== ``status`` write).
* ``status``   — show the dirty closure (``4 dirty of 1,203``) without re-deriving.
* ``rederive`` — re-derive ONLY the dirty closure through an adapter; print the
                 before/after benchmark (``re-derived 4 nodes (of 1,203)``).
* ``watch``    — live file-event loop (watchdog) that marks dirty on each change;
                 ``--rederive`` opts into re-deriving the dirty closure inline.

The propagation graph (edges) is persisted next to the sidecar as
``.dirtygraph/edges.json`` so ``status`` / ``rederive`` can rebuild it without
re-reading the original input graph every time.
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from typing import List, Optional, Tuple

import typer

from . import __version__
from .adapters import DEFAULT_ADAPTER, get_adapter
from .adapters.codegraph import CRG_DIRNAME, load_graph
from .depgraph import DepGraph
from .dirty import compute_dirty_closure, explain_dirty, mark_dirty
from .rederive import rederive as run_rederive
from .store import MISSING_HASH, STATE_DIRNAME, Store, hash_file

app = typer.Typer(
    add_completion=False,
    no_args_is_help=True,
    help="Bazel-style dirty-marking for agent code knowledge-graphs.",
)

# Edges are persisted beside the sidecar so they survive between invocations.
EDGES_FILENAME = "edges.json"


# --------------------------------------------------------------------------- #
# Edge persistence (the propagation graph)                                    #
# --------------------------------------------------------------------------- #


def _edges_path(root: Path) -> Path:
    return Store.state_dir(root) / EDGES_FILENAME


def _save_edges(root: Path, edges: List[Tuple[str, str, Optional[str]]]) -> None:
    path = _edges_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = [
        {"source": s, "target": t, "relation": r} for (s, t, r) in edges
    ]
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


def _load_edges(root: Path) -> List[Tuple[str, str, Optional[str]]]:
    path = _edges_path(root)
    if not path.is_file():
        return []
    raw = json.loads(path.read_text(encoding="utf-8"))
    return [(str(e["source"]), str(e["target"]), e.get("relation")) for e in raw]


def _build_depgraph(store: Store, root: Path) -> DepGraph:
    """Reconstruct the propagation graph from persisted edges + sidecar nodes."""
    edges = _load_edges(root)
    edge_pairs = [(s, t) for (s, t, _r) in edges]
    relations = [r for (_s, _t, r) in edges]
    return DepGraph.from_edges(
        list(store.node_ids), edge_pairs, relations=relations
    )


def _resolve_root(graph_path: Path) -> Path:
    """Resolve the sidecar root from a graph path.

    For a file input the sidecar lives beside the file. For a directory input
    the sidecar lives in that directory — EXCEPT a ``.code-review-graph`` store
    directory: its node ``file_path`` values are relative to the *repo root*
    (its parent), so resolving sources against the store dir would join every
    path under ``.code-review-graph/`` where nothing exists, every node would
    read as ``MISSING_HASH``, and a change could never be detected. Return the
    parent (repo root) in that case. The explicit ``--root`` option always wins
    (see :func:`init`).
    """
    p = graph_path
    if not p.is_dir():
        return p.parent
    if p.name == CRG_DIRNAME:
        return p.parent
    return p


def _open_store(root: Path) -> Store:
    if not Store.exists(root):
        typer.secho(
            f"no DirtyGraph state under {root}; run 'dirtygraph init <graph>' first",
            fg=typer.colors.RED,
            err=True,
        )
        raise typer.Exit(code=2)
    return Store.load(root)


def _fmt(n: int) -> str:
    return f"{n:,}"


def _is_sidecar_path(src_path: str) -> bool:
    """True if a filesystem event path is inside the ``.dirtygraph`` sidecar dir.

    The ``watch`` loop persists its own state writes there; without this filter
    a save fires a watchdog event that re-arms the loop (the save no-op guard
    in :meth:`Store.save` covers the byte-identical case, but a genuine state
    change would still echo). Ignoring the sidecar dir entirely closes it.
    Matches ``.dirtygraph`` as a whole path component so a sibling named
    ``.dirtygraph_backup`` does NOT false-positive.
    """
    if not src_path:
        return False
    return STATE_DIRNAME in Path(src_path).parts


# --------------------------------------------------------------------------- #
# init                                                                        #
# --------------------------------------------------------------------------- #


@app.command()
def init(
    graph: Path = typer.Argument(
        ..., exists=True, help="Path to a graphify graph.json or a .code-review-graph store."
    ),
    root: Optional[Path] = typer.Option(
        None,
        "--root",
        help="Directory to resolve node source paths against (default: graph's dir).",
    ),
) -> None:
    """Load an existing graph, hash every source file, and write the sidecar."""
    try:
        loaded = load_graph(graph)
    except ValueError as exc:
        # Unclassifiable path or malformed JSON (JSONDecodeError is a ValueError
        # subclass) is user error: fail with the CLI's one-line convention
        # (clean message + exit 2), like a missing state or unknown adapter —
        # not a raw traceback.
        typer.secho(f"cannot load graph: {exc}", fg=typer.colors.RED, err=True)
        raise typer.Exit(code=2)
    base = root if root is not None else _resolve_root(graph)
    base = base.resolve()

    store = Store(root=base, graph_path=str(graph), graph_kind=loaded.kind)
    for rec in loaded.nodes:
        store.add(rec.node_id, rec.source_path, label=rec.label)

    # Hash every distinct source once and stamp the clean baseline.
    hashes = store.compute_hashes()
    store.stamp_hashes(hashes)
    store.save()

    _save_edges(base, loaded.edges)

    typer.secho(
        f"initialised {_fmt(len(store))} nodes "
        f"({_fmt(len(loaded.edges))} edges, {_fmt(len(store.source_paths()))} sources) "
        f"from {loaded.kind} graph",
        fg=typer.colors.GREEN,
    )
    typer.echo(f"  state: {Store.state_path(base)}")


# --------------------------------------------------------------------------- #
# add / link                                                                  #
# --------------------------------------------------------------------------- #


@app.command()
def add(
    node_id: str = typer.Argument(..., help="Id of the derived node to register."),
    source: Path = typer.Argument(..., help="Source file this node derives from."),
    root: Path = typer.Option(
        Path("."), "--root", help="DirtyGraph root holding the sidecar."
    ),
    label: Optional[str] = typer.Option(None, "--label", help="Human-readable label."),
) -> None:
    """Register one derived node + its source dependency (creates state if absent).

    Lets a script wire up a graph node-by-node without an importable graph file —
    the manual counterpart to ``init``.
    """
    base = root.resolve()
    store = Store.load(base) if Store.exists(base) else Store(root=base)
    # Identify the file by on-disk identity, not by spelling: a graph may record
    # the same source as "./src/x.py" or an absolute path. Reusing an existing
    # stored spelling keeps one path row per file, and matching siblings through
    # the same resolver makes the pending-edit guard below cover them too (a
    # spelling mismatch used to hide the sibling and let the fresh hash advance
    # a checkpoint past un-re-derived content).
    tracked = _resolve_tracked(store, source)
    rel = next(iter(sorted(tracked))) if tracked else _as_relative(source, base)
    # Hash ONLY the new source so a later status fires on a real edit. A full
    # tree scan here would re-read every tracked file on each add — O(N) per
    # node and O(N**2) for scripted node-by-node construction. The m5
    # targeted-hashing posture applies: hash the one file that changed.
    new_hash = hash_file(source.resolve())
    # Sibling safety: the fresh hash may only advance the SHARED checkpoint
    # when every node already recording this path was checkpointed against the
    # current content. Stamping it onto siblings with a pending (dirty or
    # not-yet-marked) edit would let the next change-detection pass read the
    # file as clean, the reconciliation would silently drop those nodes from
    # the closure, and they would never be re-derived — the same loss class
    # the rederive checkpoint fix excluded failed paths from stamping for.
    # In that case the new node joins the pending closure with the recorded
    # (stale) hash instead, and the next successful rederive checkpoints the
    # whole path together (one-recorded-hash-per-path stays intact).
    siblings = [
        e for e in store
        if e.node_id != node_id and e.source_path in tracked
    ]
    if any(s.content_hash != new_hash for s in siblings):
        recorded = store.recorded_hash(rel)
        store.add(
            node_id, rel,
            content_hash=recorded if recorded is not None else MISSING_HASH,
            label=label,
        )
    else:
        store.add(node_id, rel, content_hash=new_hash, label=label)
    store.save()
    typer.secho(
        f"added node {node_id!r} <- {rel}", fg=typer.colors.GREEN
    )


@app.command()
def link(
    source: str = typer.Argument(..., help="Dependency node id (the one that changes)."),
    target: str = typer.Argument(..., help="Dependent node id (restaged on change)."),
    root: Path = typer.Option(
        Path("."), "--root", help="DirtyGraph root holding the sidecar."
    ),
    relation: Optional[str] = typer.Option(
        None, "--relation", help="Relation kind label (CALLS / IMPORTS / ...)."
    ),
) -> None:
    """Register a propagation edge ``source -> target``.

    Direction is propagation direction: a change to ``source`` restages
    ``target``. Persisted to ``.dirtygraph/edges.json``.
    """
    base = root.resolve()
    edges = _load_edges(base)
    if (source, target, relation) not in edges and not any(
        s == source and t == target for (s, t, _r) in edges
    ):
        edges.append((source, target, relation))
        _save_edges(base, edges)
        typer.secho(f"linked {source} -> {target}", fg=typer.colors.GREEN)
    else:
        typer.echo(f"edge {source} -> {target} already present")


def _as_relative(path: Path, base: Path) -> str:
    """Store a path relative to the root when possible, else absolute."""
    p = path.resolve()
    try:
        return str(p.relative_to(base.resolve()))
    except ValueError:
        return str(p)


def _resolve_tracked(store: Store, path: Path) -> set[str]:
    """The tracked source paths that resolve to the same on-disk file as ``path``.

    Shared by the targeted hash snapshot and by ``verified_paths`` reporting:
    both need the same "which stored source is this file?" matching, keyed by
    the STORED source-path spelling (relative or absolute).
    """
    abs_path = str(path.resolve())
    return {
        src for src in store.source_paths()
        if str(store.resolve(src)) == abs_path
    }


def _targeted_current_hashes(
    store: Store, base: Path, changed_paths: list[Path]
) -> dict[str, str]:
    """Build a change-detection snapshot that re-hashes ONLY the given paths.

    Every tracked source keeps its recorded hash (no disk read) so it reads as
    "unchanged"; only the named changed files are read from disk and stamped
    into the dict. Keyed by both the relative form and any stored source path
    that resolves to the same absolute file, so paths stored absolutely or with
    a different relative shape still match. This is m5's targeted single-path
    hashing, shared by ``touch`` and the ``watch --rederive`` loop.
    """
    targeted: dict[str, str] = {
        src: (store.recorded_hash(src) or MISSING_HASH)
        for src in store.source_paths()
    }
    for path in changed_paths:
        new_hash = hash_file(path)
        rel = _as_relative(path, base)
        targeted[rel] = new_hash
        for src in _resolve_tracked(store, path):
            targeted[src] = new_hash
    return targeted


# --------------------------------------------------------------------------- #
# touch / scan                                                                #
# --------------------------------------------------------------------------- #


@app.command()
def touch(
    path: Path = typer.Argument(..., help="A single source file to re-check."),
    root: Path = typer.Option(
        Path("."), "--root", help="DirtyGraph root holding the sidecar."
    ),
) -> None:
    """Re-hash ONE path; if it changed, dirty-mark its closure and persist.

    The targeted counterpart to ``scan`` — cheap when you already know which
    file an editor / agent just wrote. Only the named file is read from disk
    (every other tracked source keeps its recorded hash, so it reads as
    "unchanged"); change detection therefore touches one file, not the whole
    tree.

    Because the snapshot is targeted, the reconciliation only clears bits the
    pass could actually verify (the named file's own nodes, e.g. after a
    revert); a dirty node whose source was not re-checked keeps its bit until
    the next full pass. The printed count is the PERSISTED dirty set after the
    pass — what a following ``rederive`` would act on — not just this pass's
    closure.
    """
    base = root.resolve()
    store = _open_store(base)
    graph = _build_depgraph(store, base)

    # Targeted re-hash: re-hash ONLY the named file; every other tracked source
    # keeps its recorded hash (no disk read) so it reads as "unchanged".
    targeted = _targeted_current_hashes(store, base, [path])
    rel = _as_relative(path, base)

    result = mark_dirty(
        store, graph, current_hashes=targeted, persist=True,
        verified_paths=_resolve_tracked(store, path),
    )
    # The verdict must match what the pass actually did: changed_paths is keyed
    # by the STORED source spelling (the graph file's own spelling, recorded
    # verbatim), so compare against every stored spelling that resolves to the
    # touched file — not just the canonical relative form (`rel`).
    if result.changed_paths & _resolve_tracked(store, path):
        typer.secho(
            f"{rel} changed -> {_fmt(store.dirty_count)} dirty",
            fg=typer.colors.YELLOW,
        )
    else:
        typer.echo(f"{rel} unchanged ({_fmt(store.dirty_count)} dirty total)")


@app.command()
def scan(
    root: Path = typer.Option(
        Path("."), "--root", help="DirtyGraph root holding the sidecar."
    ),
) -> None:
    """Re-hash the whole tree and dirty-mark every affected closure (persisted)."""
    base = root.resolve()
    store = _open_store(base)
    graph = _build_depgraph(store, base)
    result = mark_dirty(store, graph, persist=True)
    color = typer.colors.YELLOW if result.dirty_count else typer.colors.GREEN
    typer.secho(
        f"{_fmt(len(result.changed_paths))} changed sources -> "
        f"{result.headline()}",
        fg=color,
    )


# --------------------------------------------------------------------------- #
# status                                                                      #
# --------------------------------------------------------------------------- #


@app.command()
def status(
    root: Path = typer.Option(
        Path("."), "--root", help="DirtyGraph root holding the sidecar."
    ),
    verbose: bool = typer.Option(
        False, "--verbose", "-v", help="List each dirty node id."
    ),
    write: bool = typer.Option(
        True, "--write/--no-write", help="Persist the dirty bits to the sidecar."
    ),
    why: bool = typer.Option(
        False,
        "--why",
        help="Explain WHY each node is dirty: the changed source (direct) or the propagation path (propagated).",
    ),
) -> None:
    """Show the dirty closure without re-deriving — the ``N dirty of TOTAL`` line."""
    base = root.resolve()
    store = _open_store(base)
    graph = _build_depgraph(store, base)
    # Hash the tree once and thread the snapshot through so the write path can
    # reuse the reconciling engine without a second disk scan.
    current_hashes = store.compute_hashes()
    result = compute_dirty_closure(store, graph, current_hashes=current_hashes)

    if write:
        # Route the write through the reconciling engine so the persisted dirty
        # set is always EXACTLY the content-hash closure: bits are cleared for
        # nodes that left the closure (e.g. a source reverted to its baseline
        # hash) before the closure's bits are set. Calling Store.mark_dirty
        # directly would only ever set bits and never clear them, leaving stale
        # dirty bits that a later rederive would act on. current_hashes is
        # reused so the tree is hashed exactly once.
        mark_dirty(store, graph, current_hashes=current_hashes, persist=True)

    color = typer.colors.YELLOW if not result.is_clean else typer.colors.GREEN
    typer.secho(f"dirty closure: {result.headline()}", fg=color)
    if result.changed_paths:
        typer.echo(f"  changed sources: {_fmt(len(result.changed_paths))}")
        typer.echo(
            f"  direct hits: {_fmt(len(result.direct))} | "
            f"propagated: {_fmt(len(result.propagated))}"
        )
    if verbose or why:
        causes = explain_dirty(store, graph, result) if why else None
        for nid in result.ordered_closure():
            mark = "*" if nid in result.direct else " "
            if why and causes is not None:
                cause = next((c for c in causes if c.node_id == nid), None)
                if cause is not None and cause.kind == "direct":
                    srcs = ", ".join(cause.sources) or "?"
                    typer.echo(f"  [direct]    {nid}  <- source: {srcs}")
                elif cause is not None and cause.kind == "propagated":
                    chain = " -> ".join(cause.via) if cause.via else "?"
                    typer.echo(f"  [propagated] {nid}  via {chain}")
                else:
                    typer.echo(f"  [{mark}] {nid}")
            else:
                typer.echo(f"  [{mark}] {nid}")


# --------------------------------------------------------------------------- #
# reset                                                                       #
# --------------------------------------------------------------------------- #


@app.command()
def reset(
    root: Path = typer.Option(
        Path("."), "--root", help="DirtyGraph root holding the sidecar."
    ),
) -> None:
    """Re-baseline the sidecar as clean: clear all dirty bits + re-stamp hashes.

    Useful when the tree is known-good (fresh clone, after a pull, before a
    benchmark) and you want a clean baseline without editing any source file
    or re-running ``init`` (which re-reads the input graph). Idempotent: a
    clean sidecar resets to clean and writes nothing new.
    """
    base = root.resolve()
    store = _open_store(base)
    cleared = store.reset()
    store.save()
    typer.secho(
        f"reset: cleared {_fmt(cleared)} dirty bit(s), "
        f"re-stamped {_fmt(len(store.source_paths()))} source hash(es)",
        fg=typer.colors.GREEN,
    )


# --------------------------------------------------------------------------- #
# rederive                                                                    #
# --------------------------------------------------------------------------- #


@app.command()
def rederive(
    root: Path = typer.Option(
        Path("."), "--root", help="DirtyGraph root holding the sidecar."
    ),
    adapter: str = typer.Option(
        DEFAULT_ADAPTER, "--adapter", "-a", help="Adapter name (echo / codegraph)."
    ),
    verbose: bool = typer.Option(
        False, "--verbose", "-v", help="List each re-derived node id."
    ),
) -> None:
    """Re-derive ONLY the dirty closure and print the before/after benchmark.

    Marks dirty first (so a fresh ``rederive`` after an edit picks up changes),
    then re-derives just the dirty subgraph through the chosen adapter, clears
    the bits, and re-stamps hashes. A second run with no edits re-derives 0.
    The tree is hashed exactly ONCE per invocation (the snapshot is shared
    between change detection and the re-derive checkpoint), not twice.
    """
    base = root.resolve()
    store = _open_store(base)
    graph = _build_depgraph(store, base)

    # Detect changes + mark before re-deriving so the engine has a dirty set.
    # Hash the tree ONCE and thread the snapshot into the engine so it does not
    # re-hash on the checkpoint pass.
    current_hashes = store.compute_hashes()
    dirty_result = mark_dirty(store, graph, current_hashes=current_hashes, persist=False)
    # Print the before-count so the benchmark reads as a before/after pair
    # (the watch --rederive loop already prints both lines), not just the
    # after line — the plan calls this the "star-the-repo" moment.
    typer.secho(f"dirty closure: {dirty_result.headline()}", fg=typer.colors.YELLOW)

    try:
        impl = get_adapter(adapter)
    except ValueError as exc:
        typer.secho(str(exc), fg=typer.colors.RED, err=True)
        raise typer.Exit(code=2)

    result = run_rederive(
        store, graph, impl, persist=True, current_hashes=current_hashes
    )

    typer.secho(result.headline(), fg=typer.colors.GREEN, bold=True)
    if result.failed:
        typer.secho(
            f"  {_fmt(result.failed_count)} failed (dirty bit kept)",
            fg=typer.colors.RED,
        )
        # Always surface failed nodes: under DIRTYGRAPH_LLM a failure means a
        # wasted call and is actionable, not just verbose detail.
        for nid, err in result.failed.items():
            typer.echo(f"    ! {nid}: {err}")
    if verbose:
        for nid in result.rederived:
            typer.echo(f"  + {nid}")


# --------------------------------------------------------------------------- #
# watch                                                                       #
# --------------------------------------------------------------------------- #


@app.command()
def watch(
    root: Path = typer.Option(
        Path("."), "--root", help="DirtyGraph root holding the sidecar."
    ),
    debounce: float = typer.Option(
        0.4, "--debounce", help="Seconds to coalesce rapid file events."
    ),
    rederive: bool = typer.Option(
        False,
        "--rederive",
        help=(
            "Opt-in: on each change event, re-derive the dirty closure through "
            "the adapter and print before/after. Off by default to avoid "
            "surprising CPU/LLM calls."
        ),
    ),
    adapter: str = typer.Option(
        DEFAULT_ADAPTER,
        "--adapter",
        "-a",
        help="Adapter for --rederive (echo / codegraph).",
    ),
) -> None:
    """Live file-event loop: on each source change, recompute + print the closure.

    Uses watchdog to observe the root tree; everything else in DirtyGraph is
    one-shot. Press Ctrl-C to stop.

    ``--rederive`` (off by default) opts into auto-re-derivation: on a debounced
    change event the dirty closure is re-derived through ``--adapter`` and the
    before/after is printed (``N dirty of TOTAL`` then ``re-derived M nodes``).
    It reuses m5's targeted single-path hashing so only the changed files are
    re-read from disk. Off by default to avoid surprising CPU/LLM calls.
    """
    try:
        from watchdog.events import FileSystemEventHandler
        from watchdog.observers import Observer
    except ImportError:  # pragma: no cover - watchdog is a declared dependency
        typer.secho(
            "the 'watchdog' package is required for 'watch'; pip install dirtygraph",
            fg=typer.colors.RED,
            err=True,
        )
        raise typer.Exit(code=2)

    base = root.resolve()
    store = _open_store(base)

    impl = None
    if rederive:
        try:
            impl = get_adapter(adapter)
        except ValueError as exc:
            typer.secho(str(exc), fg=typer.colors.RED, err=True)
            raise typer.Exit(code=2)

    typer.secho(
        f"watching {base} ({_fmt(len(store))} nodes); Ctrl-C to stop"
        + ("; auto-rederive on" if rederive else ""),
        fg=typer.colors.BLUE,
    )

    # Track which source paths fired since the last debounce so change
    # detection can re-hash ONLY those files (m5 targeted hashing) instead of
    # the whole tree on every cycle.
    state: dict = {"pending": False, "last": 0.0, "changed": set()}

    class _Handler(FileSystemEventHandler):
        def on_any_event(self, event) -> None:  # noqa: D401
            if getattr(event, "is_directory", False):
                return
            # Ignore our own sidecar writes (.dirtygraph/) so a save never
            # re-arms the loop — the save no-op guard covers the
            # byte-identical case, but a genuine state change would still echo.
            src = getattr(event, "src_path", "") or ""
            if _is_sidecar_path(src):
                return
            state["pending"] = True
            state["last"] = time.monotonic()
            state["changed"].add(src)

    observer = Observer()
    observer.schedule(_Handler(), str(base), recursive=True)
    observer.start()
    try:
        while True:
            time.sleep(debounce / 2)
            if state["pending"] and (time.monotonic() - state["last"]) >= debounce:
                state["pending"] = False
                # Swap the changed-path set so events that arrive while we
                # process this batch land in a fresh set for the next cycle.
                changed = state["changed"]
                state["changed"] = set()
                reloaded = Store.load(base)
                # Rebuild the propagation graph from the reloaded sidecar: nodes
                # and edges registered since the watcher started (add / link /
                # init in another shell) must shape this cycle's closure, not the
                # snapshot taken at start — a stale graph silently under-marks
                # the dependents of a change.
                graph = _build_depgraph(reloaded, base)
                fired = [Path(p) for p in changed]
                current = _targeted_current_hashes(reloaded, base, fired)
                # Only the fired (re-hashed) paths are verified this cycle;
                # everything else is preset to its recorded hash, so the
                # reconciliation must not clear bits it could not check.
                verified: set[str] = set()
                for p in fired:
                    verified |= _resolve_tracked(reloaded, p)
                result = mark_dirty(
                    reloaded, graph, current_hashes=current, persist=True,
                    verified_paths=verified,
                )
                if not result.is_clean:
                    typer.secho(
                        f"dirty closure: {result.headline()}",
                        fg=typer.colors.YELLOW,
                    )
                    if rederive and impl is not None:
                        red = run_rederive(
                            reloaded,
                            graph,
                            impl,
                            persist=True,
                            current_hashes=current,
                        )
                        typer.secho(red.headline(), fg=typer.colors.GREEN, bold=True)
    except KeyboardInterrupt:  # pragma: no cover - interactive
        typer.echo("\nstopped")
    finally:
        observer.stop()
        observer.join()


# --------------------------------------------------------------------------- #
# version                                                                     #
# --------------------------------------------------------------------------- #


@app.command()
def version() -> None:
    """Print the DirtyGraph version."""
    typer.echo(__version__)


def main(argv: Optional[List[str]] = None) -> None:  # pragma: no cover - entrypoint
    """Console-script entry point."""
    app(args=argv if argv is not None else sys.argv[1:])


if __name__ == "__main__":  # pragma: no cover
    main()
