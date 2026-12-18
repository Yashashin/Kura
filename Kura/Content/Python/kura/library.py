"""SQLite index over per-asset meta json (SPEC 5.3).

Meta json files are the source of truth; this index is a rebuildable cache
holding the search surface and the dependency graph (forward + reverse).
No unreal imports here - this module must stay usable outside the editor
(future standalone browser, SPEC 2).
"""
import contextlib
import functools
import os
import sqlite3
import time
import uuid

from . import config, store

_SCHEMA = """
CREATE TABLE assets (
    package TEXT PRIMARY KEY,
    class TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    size INTEGER NOT NULL,
    engine_version TEXT NOT NULL,
    ingested_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    source_project TEXT NOT NULL DEFAULT '',
    is_root INTEGER NOT NULL DEFAULT 0,
    notes TEXT NOT NULL DEFAULT ''
);
CREATE TABLE tags (
    package TEXT NOT NULL REFERENCES assets(package),
    tag TEXT NOT NULL
);
CREATE TABLE deps (
    src TEXT NOT NULL,
    dst TEXT NOT NULL
);
CREATE TABLE collections (
    package TEXT NOT NULL,
    cid TEXT NOT NULL
);
CREATE INDEX idx_tags_tag ON tags(tag);
CREATE INDEX idx_tags_package ON tags(package);
CREATE INDEX idx_deps_src ON deps(src);
CREATE INDEX idx_deps_dst ON deps(dst);
CREATE INDEX idx_collections_cid ON collections(cid);
CREATE INDEX idx_collections_package ON collections(package);
"""


def _connect():
    # Never makedirs the root here: a moved / disconnected library must
    # surface as guidance, not come back as an empty one at the stale path
    # (R2, 2026-11-17). First-run setup creates the folders explicitly.
    store.require_library_root()
    con = sqlite3.connect(config.DB_PATH)
    con.row_factory = sqlite3.Row
    return con


def rebuild_index(progress=None, total=0, metas=None, unreadable=None):
    """Full rebuild from the Meta mirror. Returns the number of entries.

    progress: optional progress(done, total, label) callable; `total` is a
    hint from the caller, since the Meta walk is a generator (this module
    stays unreal-free - kura.editor_api supplies a kura.progress.Reporter).

    Drop, recreate and refill run as ONE transaction (review 04, 2026-11-21).
    executescript() commits on its own, so the tables used to be gone and
    empty the moment the rebuild began: a meta read failing halfway left an
    index with no rows, which _ensure() then kept using - and with it the
    delete guard, which reads referrers from here, let referenced entries go.
    Now any exception rolls back to the index as it was and propagates.

    metas / unreadable (PERF-024): a Meta walk the caller already made under
    the writer lock - Verify Library's - with the damaged files it found, so
    the mirror is not walked again. Must be the complete walk: the damaged
    list still decides the incomplete-graph mark."""
    store.require_library_root()
    if metas is not None:
        metas = list(metas)
        unreadable = list(unreadable or [])
    with writer_lock():
        try:
            count = _rebuild_into(config.DB_PATH, progress, total, metas,
                                  unreadable)
        except sqlite3.DatabaseError as e:
            if not _is_corrupt(e):
                raise  # busy / locked / anything else: not ours to replace
            # Not a database / malformed (review 12): build a fresh one beside
            # it from the metas and swap it in only once it is complete - the
            # damaged file is left as it was if that fails too (SPEC 8).
            tmp = "%s.%s.rebuild" % (config.DB_PATH, uuid.uuid4().hex[:8])
            try:
                count = _rebuild_into(tmp, progress, total, metas, unreadable)
                os.replace(tmp, config.DB_PATH)
            finally:
                if os.path.exists(tmp):
                    os.remove(tmp)
        # Under the writer lock, a mark this process does not own belongs to
        # a write that failed or died; this rebuild read every meta as it is
        # now, so it covers that write (review 06). An active mark of our own
        # stays - its writer clears it once its rows are in.
        if _stale_pending():
            _remove_quietly(_pending_file())
    return count


def _is_corrupt(error):
    """Only SQLITE_CORRUPT / SQLITE_NOTADB justify replacing library.db."""
    code = getattr(error, "sqlite_errorcode", None)
    if code is not None:
        return code & 0xFF in (11, 26)
    text = str(error).lower()
    return ("file is not a database" in text
            or "database disk image is malformed" in text)


def _rebuild_into(db_path, progress, total, metas=None, given_unreadable=None):
    con = sqlite3.connect(db_path)
    # Manual transaction control: sqlite3's implicit transactions do not
    # cover DDL in every Python version, and executescript() would COMMIT.
    con.isolation_level = None
    try:
        con.execute("BEGIN IMMEDIATE")
        try:
            for table in ("collections", "deps", "tags", "assets"):
                con.execute("DROP TABLE IF EXISTS %s" % table)
            for statement in _SCHEMA.split(";"):
                if statement.strip():
                    con.execute(statement)
            count, unreadable = 0, []
            if metas is None:
                source = store.iter_metas(unreadable)
            else:
                source = metas
                unreadable.extend(given_unreadable or [])
            for m in source:
                _insert_meta(con, m)
                count += 1
                if progress is not None:
                    progress(count, max(total, count), m["package"])
            # A damaged meta may be the only referrer of something: until it
            # is repaired the reverse graph cannot prove "unused" (review 07).
            # Marked before COMMIT so the index is never complete-looking
            # without it.
            if unreadable:
                _write_marker(_incomplete_file(), "\n".join(unreadable))
            con.execute("COMMIT")
        except BaseException:
            if con.in_transaction:  # SQLite may have rolled back by itself
                con.execute("ROLLBACK")
            raise
        if not unreadable:
            _remove_quietly(_incomplete_file())
        return count
    finally:
        con.close()


# ---------------------------------------------------------------------------
# Interrupted writes and an incomplete graph (FIX-023 review 06 / 07)
# ---------------------------------------------------------------------------
# Files beside library.db, so every editor (any process) sees them.
#
# library.db.pending: a write is placing files / metas whose index rows are
# not committed yet. Created before the first file moves, removed only after
# the rows are in. A crash, a "database is locked" or any other failure in
# between leaves it, and whatever decides by the reverse graph (delete,
# clean-up, move, import closure) first rebuilds from the metas.
#
# library.db.incomplete: the last rebuild skipped damaged metas (listed in
# it); "nothing references this" cannot be trusted until they are repaired.

def _pending_file():
    return config.DB_PATH + ".pending"


def _incomplete_file():
    return config.DB_PATH + ".incomplete"


def _read_marker(path):
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except FileNotFoundError:
        return None


def _write_marker(path, text):
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())


def _remove_quietly(path):
    try:
        os.remove(path)
    except FileNotFoundError:
        pass


# ---------------------------------------------------------------------------
# Writer exclusion (FIX-023 review 06, revision 1)
# ---------------------------------------------------------------------------
# One OS lock per library (library.db.lock beside the index), held for the
# whole of every operation that writes - from the graph decision through the
# last file and index row, rebuilds included. Reentrant inside one process,
# so a locked operation may call another. The OS drops it when a process
# dies, which is what lets a stale pending mark be recovered safely: whoever
# holds the lock and sees a mark it does not own knows that writer is gone.

LOCK_TIMEOUT = 10.0
_lock = {"path": None, "depth": 0, "file": None}
_active_tokens = []  # pending marks this process has open, outermost first


def _lock_file():
    return config.DB_PATH + ".lock"


def _os_lock(f):
    if os.name == "nt":
        import msvcrt
        f.seek(0)
        msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl
        fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)


def _os_unlock(f):
    if os.name == "nt":
        import msvcrt
        f.seek(0)
        msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        import fcntl
        fcntl.flock(f.fileno(), fcntl.LOCK_UN)


@contextlib.contextmanager
def writer_lock():
    store.require_library_root()
    path = os.path.normcase(os.path.abspath(_lock_file()))
    if _lock["depth"]:
        if _lock["path"] != path:
            raise RuntimeError(
                "The Kura library changed while an operation on %s was still "
                "running - nothing was changed in the new one." % _lock["path"])
        _lock["depth"] += 1
        try:
            yield
        finally:
            _lock["depth"] -= 1
        return
    f = open(path, "a+b")
    deadline = time.monotonic() + LOCK_TIMEOUT
    while True:
        try:
            _os_lock(f)
            break
        except OSError:
            if time.monotonic() >= deadline:
                f.close()
                raise RuntimeError(
                    "Another Kura operation (possibly in another editor) is "
                    "still writing to this library - nothing was changed. "
                    "Wait for it to finish, then try again.")
            time.sleep(0.05)
    _lock.update(path=path, depth=1, file=f)
    try:
        yield
    finally:
        # A mark still open when the outermost lock goes was abandoned by an
        # exception: it stays on disk and reads as stale from now on.
        del _active_tokens[:]
        _lock.update(path=None, depth=0, file=None)
        try:
            _os_unlock(f)
        finally:
            f.close()


def locked(fn):
    """Run a whole library operation under writer_lock()."""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        with writer_lock():
            return fn(*args, **kwargs)
    return wrapper


def _stale_pending():
    token = _read_marker(_pending_file())
    return token is not None and token not in _active_tokens


@contextlib.contextmanager
def pending_write():
    """Wrap a write that changes metas / files and then the index.

    Holds the writer lock throughout, checks the SQLite write lock once up
    front (a busy index refuses before any file is placed), then marks the
    write pending until the block finishes without an exception. A failure
    keeps the mark: the next guarded read rebuilds instead of trusting rows
    that never got written."""
    with writer_lock():
        token = begin_pending()
        try:
            yield
        except BaseException:
            abandon_pending(token)
            raise
        end_pending(token)


def begin_pending():
    """pending_write() for code whose write spans several exits: returns a
    token for end_pending(), called once the index rows are committed. The
    caller must hold writer_lock() (ingest / pack commit are @locked). A
    nested call joins the outer mark (returns None)."""
    if not _lock["depth"]:
        raise RuntimeError("begin_pending() needs writer_lock()")
    if _active_tokens:
        _active_tokens.append(None)
        return None
    # An earlier failed write's mark is settled first - overwriting it with
    # this write's token would clear it on this write's success.
    con = _ensure_complete()
    try:
        con.isolation_level = None
        con.execute("BEGIN IMMEDIATE")
        con.execute("ROLLBACK")
    finally:
        con.close()
    token = uuid.uuid4().hex
    _write_marker(_pending_file(), token)
    _active_tokens.append(token)
    return token


def mark_pending():
    """begin_pending() for a caller that is about to rebuild the WHOLE index
    from a complete walk of its own - Verify Library (PERF-024). Writes the
    durable mark before the first meta is touched, without settling an
    earlier mark first (the caller's rebuild covers it - settling it would
    be a second full walk) and without opening library.db (it may be the
    corrupt file this rebuild replaces). Cleared by end_pending() only once
    that rebuild succeeded; any failure leaves it for recovery."""
    if not _lock["depth"]:
        raise RuntimeError("mark_pending() needs writer_lock()")
    if _active_tokens:
        _active_tokens.append(None)
        return None
    token = uuid.uuid4().hex
    _write_marker(_pending_file(), token)
    _active_tokens.append(token)
    return token


def end_pending(token):
    if token in _active_tokens:
        _active_tokens.remove(token)
    if token is not None and _read_marker(_pending_file()) == token:
        _remove_quietly(_pending_file())


def abandon_pending(token):
    """A write stopped after begin_pending(): forget the token in-process
    but leave the mark on disk for recovery."""
    if token in _active_tokens:
        _active_tokens.remove(token)


def _ensure_complete(for_unused=False):
    """Connection for a decision that relies on the dependency graph.

    Settles a missing index and a stale pending mark under the writer lock
    BEFORE reading the incomplete mark - the lazy rebuild of a lost
    library.db is what discovers damaged metas (revision 1)."""
    if not os.path.isfile(config.DB_PATH) or _stale_pending():
        try:
            with writer_lock():
                if not os.path.isfile(config.DB_PATH) or _stale_pending():
                    rebuild_index()
        except (OSError, sqlite3.Error) as e:
            raise RuntimeError(
                "The library index is missing or an earlier write did not "
                "finish updating it, and rebuilding it failed (%s) - nothing "
                "was changed. Run Verify Library once the library is "
                "reachable, then try again." % e)
    if for_unused and os.path.exists(_incomplete_file()):
        damaged = (_read_marker(_incomplete_file()) or "").split()
        raise RuntimeError(
            "The library has metadata that cannot be read (%s), so Kura "
            "cannot tell what still references what - nothing was changed. "
            "Restore those .json files from a backup, run Verify Library, "
            "then try again." % ", ".join(damaged[:10]))
    return _ensure()


def _insert_meta(con, m):
    con.execute(
        "INSERT OR REPLACE INTO assets VALUES (?,?,?,?,?,?,?,?,?,?)",
        (m["package"], m["class"], m["sha256"], m["size"],
         m["engine_version"], m["ingested_at"], m["updated_at"],
         m.get("source_project", ""), int(bool(m.get("is_root"))),
         m.get("notes", "")))
    con.execute("DELETE FROM tags WHERE package=?", (m["package"],))
    con.executemany("INSERT INTO tags VALUES (?,?)",
                    [(m["package"], t) for t in m.get("tags", [])])
    con.execute("DELETE FROM deps WHERE src=?", (m["package"],))
    con.executemany("INSERT INTO deps VALUES (?,?)",
                    [(m["package"], d) for d in m.get("hard_deps", [])])
    con.execute("DELETE FROM collections WHERE package=?", (m["package"],))
    con.executemany("INSERT INTO collections VALUES (?,?)",
                    [(m["package"], c) for c in m.get("collections", [])])


def update_entry(meta):
    """Refresh one entry's index rows from its meta dict (after a meta edit)."""
    con = _ensure()
    try:
        _insert_meta(con, meta)
        con.commit()
    finally:
        con.close()


def update_entries(metas):
    """Refresh several entries' index rows in ONE transaction, after a batch
    write. Returns the number of entries written.

    update_entry() per package opens, commits and closes its own connection;
    at batch scale that costs as much as the rebuild_index() it was meant to
    replace (6 ms x 200 entries, measured 2026-08-23). One connection and one
    commit brings the same 200 entries down to a few milliseconds.

    Only ever adds or replaces rows - a caller that removed entries wants
    remove_entry() or a full rebuild_index()."""
    metas = [m for m in metas if m]
    if not metas:
        return 0
    con = _ensure()
    try:
        for m in metas:
            _insert_meta(con, m)
        con.commit()
    finally:
        con.close()
    return len(metas)


def remove_entry(package):
    con = _ensure()
    try:
        con.execute("DELETE FROM collections WHERE package=?", (package,))
        con.execute("DELETE FROM deps WHERE src=?", (package,))
        con.execute("DELETE FROM tags WHERE package=?", (package,))
        con.execute("DELETE FROM assets WHERE package=?", (package,))
        con.commit()
    finally:
        con.close()


def remove_entries(packages):
    """remove_entry() for many entries: one connection, one transaction
    (PERF-024). Callers pass only entries already gone from disk (a delete's
    successfully archived groups). Any failure rolls the whole removal back
    and propagates, so a caller inside pending_write() keeps its pending mark
    and the next graph read rebuilds from the metas."""
    rows = [(str(p),) for p in dict.fromkeys(packages)]
    if not rows:
        return 0
    con = _ensure()
    con.isolation_level = None
    try:
        con.execute("BEGIN IMMEDIATE")
        try:
            con.executemany("DELETE FROM collections WHERE package=?", rows)
            con.executemany("DELETE FROM deps WHERE src=?", rows)
            con.executemany("DELETE FROM tags WHERE package=?", rows)
            con.executemany("DELETE FROM assets WHERE package=?", rows)
            con.execute("COMMIT")
        except BaseException:
            if con.in_transaction:
                con.execute("ROLLBACK")
            raise
    finally:
        con.close()
    return len(rows)


@contextlib.contextmanager
def _read_snapshot(con):
    """One short read transaction (PERF-024): every SELECT inside sees the
    same committed state - a writer committing between two of them cannot
    show half its change - and it ends before the caller does any file I/O.
    Also what makes many small SELECTs cheap: one lock instead of one per
    statement."""
    con.isolation_level = None
    con.execute("BEGIN")
    try:
        yield con
    finally:
        if con.in_transaction:
            con.execute("COMMIT")


# Packages per IN (...) list when search() reads tags - well below SQLite's
# default 999-parameter limit.
TAG_BATCH = 500


def require_complete_graph():
    """Refuse (RuntimeError) unless the reverse graph is trustworthy - for
    callers that judge "unreferenced" via referrers_of()."""
    _ensure_complete(for_unused=True).close()


def _ensure():
    if not os.path.isfile(config.DB_PATH):
        rebuild_index()
    return _connect()


# ---------------------------------------------------------------------------
# Queries
# ---------------------------------------------------------------------------

def search(text=None, tags=None, folder=None, roots_only=False, sort="updated",
           collection=None, unsorted=False):
    """Search entries; returns a list of dicts (each with its "tags" list).

    text: case-insensitive substring on package path / notes
    tags: entry must carry ALL given tags (AND)
    folder: library-relative folder prefix, e.g. "Master"
    roots_only: only entries the user actively ingested (SPEC Q10)
    sort: "updated" (newest first) or "name"
    collection: only entries in this collection id (SPEC F8)
    unsorted: only ROOT entries in no collection at all - the F8 to-file queue
    """
    where, params = [], []
    if text:
        like = "%" + str(text).lower() + "%"
        where.append("(lower(package) LIKE ? OR lower(notes) LIKE ?)")
        params += [like, like]
    if folder:
        prefix = store.package_of(folder)
        where.append("(package LIKE ? OR package LIKE ?)")
        params += [prefix + "/%", prefix]
    if roots_only:
        where.append("is_root = 1")
    if collection:
        where.append("package IN (SELECT package FROM collections WHERE cid=?)")
        params.append(str(collection))
    if unsorted:
        where.append("is_root = 1 AND package NOT IN "
                     "(SELECT package FROM collections)")
    tags = list(tags or [])
    if tags:
        where.append(
            "package IN (SELECT package FROM tags WHERE tag IN (%s) "
            "GROUP BY package HAVING COUNT(DISTINCT tag) = ?)"
            % ",".join("?" * len(tags)))
        params += tags + [len(tags)]
    sql = "SELECT * FROM assets"
    if where:
        sql += " WHERE " + " AND ".join(where)
    sql += (" ORDER BY updated_at DESC" if sort == "updated"
            else " ORDER BY package COLLATE NOCASE")
    con = _ensure()
    try:
        # Rows and their tags from one snapshot, tags in bounded batches
        # instead of one SELECT per row (PERF-024). Per package the order is
        # the old "ORDER BY tag".
        with _read_snapshot(con):
            rows = [dict(r) for r in con.execute(sql, params)]
            by_package = {}
            for r in rows:
                r["tags"] = by_package.setdefault(r["package"], [])
            names = list(by_package)
            for start in range(0, len(names), TAG_BATCH):
                chunk = names[start:start + TAG_BATCH]
                for package, tag in con.execute(
                        "SELECT package, tag FROM tags WHERE package IN (%s) "
                        "ORDER BY package, tag" % ",".join("?" * len(chunk)),
                        chunk):
                    by_package[package].append(tag)
        return rows
    finally:
        con.close()


# A collection holds ROOTS (SPEC F8: "only roots need filing"). An entry's
# membership ids stay in its meta when it stops being a root - Unset Root is
# a flag edit, and setting it again should bring the filing back - but while
# it is not a root it is not a member: not counted, not gathered by "Import
# this collection", and not shown by the panel's collection grid, which has
# always listed roots only. Until 2026-11-21 the counts and the import still
# included such entries, so a collection could read 1 and show nothing
# (review 13). The same holds for memberships older metas already carry.
_ROOT_MEMBERS = ("SELECT c.cid, c.package FROM collections c JOIN assets a "
                 "ON a.package = c.package WHERE a.is_root = 1")


def packages_in_collection(cid, roots_only=False):
    """Entries assigned to a collection (SPEC F8). Lets catalog.py touch only
    the metas that actually carry the id instead of walking the whole mirror.

    roots_only: just the members in the F8 sense (see _ROOT_MEMBERS) - what
    a collection holds. Without it, every entry carrying the id, which is
    what a meta edit (deleting the collection) has to reach."""
    sql = ("SELECT package FROM (%s) WHERE cid=? ORDER BY package"
           % _ROOT_MEMBERS) if roots_only else \
        "SELECT package FROM collections WHERE cid=? ORDER BY package"
    con = _ensure()
    try:
        return [r[0] for r in con.execute(sql, (str(cid),))]
    finally:
        con.close()


def collection_memberships():
    """{cid: set of member packages} for every collection that has any - lets
    catalog.list_tree() roll counts up a subtree without counting an entry
    filed in two of its branches twice. Root members only (F8)."""
    con = _ensure()
    try:
        out = {}
        for cid, package in con.execute(_ROOT_MEMBERS):
            out.setdefault(cid, set()).add(package)
        return out
    finally:
        con.close()


def collection_counts():
    """{cid: member count} plus "" -> number of unfiled roots (F8 Unsorted).
    Root members only, like everything that reads a collection (F8)."""
    con = _ensure()
    try:
        counts = {r[0]: r[1] for r in con.execute(
            "SELECT cid, COUNT(*) FROM (%s) GROUP BY cid" % _ROOT_MEMBERS)}
        counts[""] = con.execute(
            "SELECT COUNT(*) FROM assets WHERE is_root = 1 AND package NOT IN "
            "(SELECT package FROM collections)").fetchone()[0]
        return counts
    finally:
        con.close()


def all_tags():
    con = _ensure()
    try:
        return [r[0] for r in con.execute(
            "SELECT DISTINCT tag FROM tags ORDER BY tag")]
    finally:
        con.close()


def dependencies_of(package):
    """Direct hard deps of an entry (library packages only)."""
    con = _ensure()
    try:
        return [r[0] for r in con.execute(
            "SELECT dst FROM deps WHERE src=? ORDER BY dst", (str(package),))]
    finally:
        con.close()


def referrers_of(package):
    """Entries that directly depend on the given package (reverse edges);
    delete guard / conflict impact list / detail panel (SPEC 5.3)."""
    con = _ensure_complete()
    try:
        return [r[0] for r in con.execute(
            "SELECT src FROM deps WHERE dst=? ORDER BY src", (str(package),))]
    finally:
        con.close()


def referrers_of_many(packages):
    """{package: referrers_of(package)} for many packages (PERF-024): one
    connection, one read snapshot, IN (...) lists of TAG_BATCH - not one
    connection and query per conflict. Same sorted lists, [] for a package
    nothing references."""
    wanted = list(dict.fromkeys(str(p) for p in packages))
    out = {p: [] for p in wanted}
    if not wanted:
        return out
    con = _ensure_complete()
    try:
        with _read_snapshot(con):
            for start in range(0, len(wanted), TAG_BATCH):
                chunk = wanted[start:start + TAG_BATCH]
                for dst, src in con.execute(
                        "SELECT dst, src FROM deps WHERE dst IN (%s) "
                        "ORDER BY dst, src" % ",".join("?" * len(chunk)),
                        chunk):
                    out[dst].append(src)
    finally:
        con.close()
    return out


def deletable_closure(packages):
    """Resolve a delete request into what would actually leave the library
    (SPEC F4 unused dependencies, 2026-08-02).

    Deleting a material must not strand the textures it dragged in: they are
    non-root entries (they only ever entered as auto-collected dependencies,
    SPEC 3) and nothing else references them once their referrer is gone.

    Start from the requested entries plus every non-root entry reachable
    through their dependency edges, then shrink: anything still referenced
    from OUTSIDE the set survives - and a survivor keeps its own dependencies
    alive in turn. The fixpoint is the largest set whose referrers all live
    inside it, so whole chains (MI -> M -> T) collapse together while a shared
    master and its textures stay put.

    An empty `packages` asks for the library-wide sweep: every dependency
    nobody references any more (F4 Clean Unused Dependencies).

    Roots are never candidates - a texture the user ingested on purpose stays
    even with no referrer; Set as Root is how you pin one (SPEC F4).
    """
    targets = list(dict.fromkeys(str(p) for p in packages))
    con = _ensure_complete(for_unused=True)
    try:
        with _read_snapshot(con):  # entries, roots and edges of one state
            known = {r[0] for r in con.execute("SELECT package FROM assets")}
            non_roots = {r[0] for r in con.execute(
                "SELECT package FROM assets WHERE is_root = 0")}
            deps, referrers = {}, {}
            for src, dst in con.execute("SELECT src, dst FROM deps"):
                deps.setdefault(src, set()).add(dst)
                referrers.setdefault(dst, set()).add(src)
    finally:
        con.close()

    if targets:
        candidates, seen, queue = set(), set(), list(targets)
        while queue:
            pkg = queue.pop()
            if pkg in seen:
                continue
            seen.add(pkg)
            for dep in deps.get(pkg, ()):
                if dep not in known:
                    continue  # broken edge; Verify Library reports it
                queue.append(dep)
                if dep in non_roots:
                    candidates.add(dep)
        candidates -= set(targets)
    else:
        candidates = set(non_roots)

    keep = _self_contained(set(targets) | candidates, referrers)

    return {
        "deletable": sorted(keep),
        "unused_deps": sorted(keep - set(targets)),
        # Requested entries that the guard will refuse, with the referrers
        # that hold them (same reason delete_entry raises).
        "blocked": {p: sorted(referrers.get(p, set()) - keep)
                    for p in targets if p not in keep},
    }


def _self_contained(keep, referrers):
    """Shrink a set to the largest subset whose every referrer lies inside
    it - the one rule behind both the delete preview and the delete itself.

    The largest such subset is unique, so how it is reached does not change
    it. PERF-024: a queue instead of re-scanning the sorted set until nothing
    changes - an entry referenced from outside leaves, and that makes each
    entry it references referenced from outside in turn. Needs the forward
    edges, which are derived from `referrers` here."""
    keep = set(keep)
    deps = {}
    for dst, srcs in referrers.items():
        for src in srcs:
            deps.setdefault(src, set()).add(dst)
    queue = [p for p in keep if not referrers.get(p, set()) <= keep]
    while queue:
        pkg = queue.pop()
        if pkg not in keep:
            continue
        keep.discard(pkg)
        for dep in deps.get(pkg, ()):
            if dep in keep:
                queue.append(dep)
    return keep


def deletable_subset(packages):
    """Which of exactly these entries one delete may archive together
    (review 09, 2026-11-21): the largest subset nothing outside it refers
    to - the rule deletable_closure() previews, applied to what the user
    finally ticked. Entries referencing only each other (a cycle) go
    together; anything held from outside stays, and so does whatever it
    holds. Returns {"deletable": [...], "blocked": {package: [outside
    referrers, ...]}, "groups": [[...], ...]}.

    groups splits "deletable" into sets connected by references (either
    direction). Each has to leave the library whole or not at all - archiving
    a dependency and then failing on the entry using it would leave a live
    entry pointing at nothing - while unrelated groups need not wait on each
    other (review 09)."""
    wanted = list(dict.fromkeys(str(p) for p in packages))
    con = _ensure_complete(for_unused=True)
    try:
        with _read_snapshot(con):
            referrers, deps = {}, {}
            for src, dst in con.execute("SELECT src, dst FROM deps"):
                referrers.setdefault(dst, set()).add(src)
                deps.setdefault(src, set()).add(dst)
    finally:
        con.close()
    keep = _self_contained(wanted, referrers)
    deletable = [p for p in wanted if p in keep]
    # Each group in input order, by position (PERF-024): the old
    # "[p for p in deletable if p in set(group)]" rebuilt the set per
    # element and rescanned every input per group.
    position = {p: i for i, p in enumerate(deletable)}
    groups, seen = [], set()
    for start in deletable:
        if start in seen:
            continue
        group, queue = [], [start]
        seen.add(start)
        while queue:
            pkg = queue.pop()
            group.append(pkg)
            for other in (referrers.get(pkg, set()) | deps.get(pkg, set())):
                if other in keep and other not in seen:
                    seen.add(other)
                    queue.append(other)
        groups.append(sorted(group, key=position.__getitem__))
    return {"deletable": deletable,
            "blocked": {p: sorted(referrers.get(p, set()) - keep)
                        for p in wanted if p not in keep},
            "groups": groups}


def closure(packages):
    """Transitive hard-dep closure over the library graph (roots included).
    Computed live at import time (SPEC F3): a master updated after ingest
    pulls in its current deps, not a frozen snapshot. Raises on missing
    entries (broken library reference)."""
    con = _ensure_complete()
    try:
        seen, queue, missing = set(), [str(p) for p in packages], []
        # One short read snapshot for the whole walk (PERF-024): the same
        # queries, but every one sees the same graph - a writer committing
        # in between cannot mix two states - and one lock instead of two per
        # package. No file I/O happens inside it.
        with _read_snapshot(con):
            while queue:
                pkg = queue.pop()
                if pkg in seen:
                    continue
                seen.add(pkg)
                row = con.execute(
                    "SELECT 1 FROM assets WHERE package=?", (pkg,)).fetchone()
                if row is None:
                    missing.append(pkg)
                    continue
                queue += [r[0] for r in con.execute(
                    "SELECT dst FROM deps WHERE src=?", (pkg,))]
        if missing:
            raise RuntimeError(
                "Library dependency graph is broken; missing entries: %s "
                "(run Rescan Library)" % sorted(missing))
        return sorted(seen)
    finally:
        con.close()
