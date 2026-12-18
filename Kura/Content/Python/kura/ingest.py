"""Ingest (SPEC F1): validate placement, collect deps, preview, commit.

Kura validates but never moves assets (SPEC 5.4): the user arranges them
under /Game/_AssetLib in the Content Browser before sending. Preview and
commit share one analysis pass; commit re-runs it so decisions always apply
to the current on-disk state.
"""
import collections
import hashlib
import json
import os
import shutil

import unreal

from . import catalog, config, deps, library, pcg, progress, store


def content_dir():
    return os.path.normpath(unreal.SystemLibrary.get_project_content_directory())


def package_to_file(pkg):
    """Project-side .uasset path of a /Game package."""
    pkg = str(pkg)
    if not pkg.startswith("/Game/"):
        raise ValueError("Not a /Game/ package: %s" % pkg)
    rel = pkg[len("/Game/"):]
    return os.path.join(content_dir(), *rel.split("/")) + ".uasset"


def package_file_or_none(pkg):
    """package_to_file() for callers that want "nothing to scan here" instead
    of an exception: None for a non-/Game package or one with no file yet."""
    try:
        path = package_to_file(pkg)
    except ValueError:
        return None
    return path if os.path.isfile(path) else None


def engine_version():
    # "5.7.0-12345678+++UE5+Release-5.7" -> "5.7.0"
    return str(unreal.SystemLibrary.get_engine_version()).split("-")[0]


def is_headless():
    """Commandlet / unattended runs: thumbnail rendering and other Slate-adjacent
    calls are off-limits. Canonical check lives in kura.progress - slow-task
    dialogs are off-limits for the same reason."""
    return progress.is_headless()


_MATERIAL_CLASSES = ("Material", "MaterialInstanceConstant")


def _render_thumbnail(pkg, cls):
    """Render one library PNG from the current project's asset (SPEC 7.2).

    Material-family assets render with the configured preview mesh applied
    transiently - the project asset itself keeps its default sphere
    thumbnail (decision 2026-07-12)."""
    lib = unreal.KuraThumbnailLibrary
    png = store.thumb_file(pkg)
    if cls in _MATERIAL_CLASSES and config.MATERIAL_PREVIEW_MESH:
        return lib.export_material_thumbnail_png(
            pkg, png, config.MATERIAL_PREVIEW_MESH,
            config.THUMB_ORBIT_PITCH, config.THUMB_ORBIT_YAW,
            config.THUMB_ORBIT_ZOOM, config.THUMB_RESOLUTION)
    # No preview mesh configured -> UE's own default thumbnail (the sphere for
    # materials), same as the Content Browser (SPEC 7.2).
    return lib.export_thumbnail_png(pkg, png, config.THUMB_RESOLUTION)


# Last successful render per package, in this editor process only (PERF-024):
# {package: (key, (png size, png mtime_ns))}. Nothing is persisted - a new
# editor session renders everything once again.
_THUMBS = collections.OrderedDict()
THUMB_CACHE_MAX = 4096


def _thumb_key(item, batch_digest):
    """What a thumbnail render depends on, or None if it cannot be pinned
    down. The batch digest covers every package of the send with its project
    digest - a material's look comes from its master and textures, so any
    change anywhere in the batch counts (conservative: a different selection
    is a different batch). Statuses are left out, so a first send ("new")
    can be reused by the identical second one ("same")."""
    if not batch_digest or not item.get("sha256"):
        return None
    return (config.library_identity(), item["package"], item["class"],
            item["sha256"], batch_digest, config.MATERIAL_PREVIEW_MESH,
            config.THUMB_ORBIT_PITCH, config.THUMB_ORBIT_YAW,
            config.THUMB_ORBIT_ZOOM, config.THUMB_RESOLUTION)


def _batch_digest(batch):
    rows = sorted((str(i["package"]), i.get("sha256")) for i in batch)
    if any(sha is None for _p, sha in rows):
        return None  # an unhashed member: never reuse anything
    return hashlib.sha256(json.dumps(rows).encode("utf-8")).hexdigest()


def _png_stat(package):
    """(size, mtime_ns) of a non-empty library PNG, else None. One stat per
    batch item - no reading, no walk."""
    try:
        st = os.stat(store.thumb_file(package))
    except OSError:
        return None
    return (st.st_size, st.st_mtime_ns) if st.st_size > 0 else None


def _reusable(item, key):
    """An identical re-send ("same") whose PNG is still exactly the one the
    last successful render with this key wrote. New and updated entries are
    always drawn."""
    if key is None or item.get("status") != "same":
        return False
    hit = _THUMBS.get(item["package"])
    if hit is None or hit[0] != key or hit[1] != _png_stat(item["package"]):
        return False
    _THUMBS.move_to_end(item["package"])
    return True


def _remember(item, key):
    stat = _png_stat(item["package"])
    if key is None or stat is None:
        _THUMBS.pop(item["package"], None)
        return
    _THUMBS[item["package"]] = (key, stat)
    _THUMBS.move_to_end(item["package"])
    while len(_THUMBS) > THUMB_CACHE_MAX:
        _THUMBS.popitem(last=False)


def _forget_thumbnails(packages):
    for package in packages:
        _THUMBS.pop(str(package), None)


def _export_thumbnails(items, batch=None):
    """Write thumbnail PNGs into the Meta mirror (SPEC 7.2). New and updated
    entries are always rendered, and so is anything whose inputs may have
    changed: a different render setting, library or batch content, a PNG
    that is missing, empty or not the one Kura last wrote. Only an identical
    re-send skips its render (PERF-024; see _thumb_key). PCG assets are
    left out: no thumbnail renderer exists for them, so a render only logs a
    warning (SPEC F9).

    batch: every item of the send (including any the caller does not
    render), for the batch digest; defaults to `items`."""
    if is_headless():
        return
    digest = _batch_digest(items if batch is None else batch)
    items = [i for i in items if not i.get("pcg")]
    keys = [_thumb_key(i, digest) for i in items]
    todo = [(i, k) for i, k in zip(items, keys) if not _reusable(i, k)]
    # The slowest phase of an upload by far - one render per asset.
    with progress.Reporter("Kura: rendering thumbnails") as report:
        for idx, (item, key) in enumerate(todo, 1):
            report(idx, len(todo), item["package"])
            if _render_thumbnail(item["package"], item["class"]):
                _remember(item, key)
            else:
                _forget_thumbnails([item["package"]])  # never cache failure
                unreal.log_warning("Kura: no thumbnail written for %s"
                                   % item["package"])


def rerender_thumbnails(packages):
    """Re-render library PNGs without a re-ingest (SPEC 7.2, 2026-07-12).

    The render can only see assets in the CURRENT project, and the library
    thumbnail must show the library version - so each package must exist in
    the project at its stable path with the same hash as its library entry.
    """
    if is_headless():
        return {"ok": False, "rendered": [],
                "errors": ["Thumbnail rendering is unavailable in headless runs"]}
    errors, rendered = [], []
    todo = [str(p) for p in packages]
    # An explicit refresh always renders, and the next ordinary Send must
    # not trust a key recorded before it (PERF-024).
    _forget_thumbnails(todo)
    with progress.Reporter("Kura: rendering thumbnails") as report:
        for idx, pkg in enumerate(todo, 1):
            report(idx, len(todo), pkg)
            meta = store.load_meta(pkg)
            if meta is None:
                errors.append("%s: not a library entry" % pkg)
                continue
            if meta.get("class") in config.PCG_ROOT_CLASSES:
                errors.append("%s: PCG graphs have no thumbnail - the panel "
                              "shows a PCG tile for them instead" % pkg)
                continue
            src = package_to_file(pkg)
            if not os.path.isfile(src):
                errors.append("%s: not present in the current project - "
                              "import it first" % pkg)
                continue
            if store.sha256_of(src) != meta["sha256"]:
                # The usual cause is a deliberate edit - most often a new
                # thumbnail angle, which lives inside the .uasset and so
                # changes the hash. Leading with "overwrite" would tell the
                # user to throw that work away; re-sending is what they want.
                errors.append("%s: the project file differs from the library "
                              "version, and the library thumbnail must show "
                              "the library version. If you changed this asset "
                              "on purpose (a new thumbnail angle counts - it "
                              "is stored in the .uasset), send it to Kura "
                              "again to update the library. Only import "
                              "(overwrite) if you want to discard the project "
                              "copy's changes." % pkg)
                continue
            if _render_thumbnail(pkg, meta["class"]):
                rendered.append(pkg)
            else:
                errors.append("%s: render failed - see Output Log" % pkg)
    return {"ok": not errors, "errors": errors, "rendered": rendered}


def _cleanup_staging(paths, stop_dir=None):
    """Best-effort removal of leftover staging copies (+ now-empty dirs)."""
    for tmp in paths:
        try:
            os.remove(tmp)
        except OSError:
            pass
        if stop_dir is None:
            stop_dir = config.TREE_DIR
        store._prune_empty_dirs(os.path.dirname(tmp), stop_dir)


def _redirectors_under_prefix():
    ar = unreal.AssetRegistryHelpers.get_asset_registry()
    f = unreal.ARFilter(
        package_paths=[config.LIB_PREFIX], recursive_paths=True,
        class_paths=[unreal.TopLevelAssetPath("/Script/CoreUObject", "ObjectRedirector")])
    return sorted({str(ad.package_name) for ad in ar.get_assets(f) or []})


def fixup_redirectors():
    """Fix Up Redirectors on /Game/_AssetLib (SPEC F1 step 2). Returns the
    redirectors still there afterwards - normally none.

    Goes through the plugin's C++ library: IAssetTools::FixupReferencers is
    not exposed to Python, and the AssetTools.fixup_referencers this used to
    call does not exist on 5.7 / 5.8, so any redirector under the prefix
    blocked the whole upload with an AttributeError (2026-11-19)."""
    redirectors = _redirectors_under_prefix()
    if not redirectors:
        return []
    # Package names, not loaded objects: a reference held here would keep a
    # redirector alive and stop the engine deleting it. Ends with the
    # engine's Redirector Update Report window, as the Content Browser
    # command does; returns False (and does nothing) headless.
    unreal.KuraThumbnailLibrary.fixup_redirectors(redirectors)
    left = _redirectors_under_prefix()
    unreal.log("Kura: fixed up redirectors under %s (%d left)"
               % (config.LIB_PREFIX, len(left)))
    return left


def dirty_packages(packages):
    """[(name, UPackage)] for the given packages that hold unsaved edits.

    Only a package already loaded in memory can be dirty, so this asks the
    editor for its dirty list rather than touching each package (see
    _save_dirty for why that matters)."""
    wanted = set(packages)
    out = []
    for package in unreal.EditorLoadingAndSavingUtils.get_dirty_content_packages():
        # A UPackage's own name IS its package path; get_path_name() agrees for
        # a top-level object, and checking both keeps this honest either way.
        for name in (str(package.get_name()), str(package.get_path_name())):
            if name in wanted:
                out.append((name, package))
                break
    return out


def _save_dirty(packages):
    """Save the batch members that hold unsaved edits, so the comparison runs
    against what is on disk (SPEC 8). Returns (saved, failed): the packages
    saved, and the ones still unsaved afterwards.

    Asks the editor for its dirty list instead of calling
    save_asset(pkg, only_if_dirty) per package: that helper load()s the asset
    BEFORE it looks at the dirty flag (UE 5.7 UEditorAssetSubsystem::SaveAsset),
    which pulled every texture in the closure into memory for nothing - 1.15 s
    vs 0.00 s (measured 2026-08-09). Both paths end in the same
    UEditorLoadingAndSavingUtils::SavePackages.

    A save can fail (read-only file, source control lock, full disk), and the
    edits then exist only in memory: comparing or copying the file on disk
    would upload the old version - or call it Identical. Until 2026-11-21
    every package was counted as saved before SavePackages ran and its result
    was ignored (review 05). Now a package is saved only if the call reported
    success AND the editor no longer lists it as dirty; when the call fails
    without saying which, the whole attempt counts as failed."""
    dirty = dirty_packages(packages)
    if not dirty:
        return [], []
    names = [name for name, _package in dirty]
    ok = unreal.EditorLoadingAndSavingUtils.save_packages(
        [package for _name, package in dirty], True)
    still = {name for name, _package in dirty_packages(names)}
    if ok is False and not still:
        still = set(names)
    return [n for n in names if n not in still], sorted(still)


def _settle_dirty(roots, d, on_reread=None, limit=20):
    """Save dirty closure members until saving reveals nothing new (FIX-023
    review 11). Saving A can add A -> B where B is itself dirty: the
    closure is collected again after every save round, and any newly dirty
    member is saved in turn. Returns (closure, unsaved); stops with the
    still-dirty members as unsaved when a round makes no progress or the
    round limit is reached."""
    for _round in range(limit):
        saved, unsaved = _save_dirty(d["game"])
        if unsaved:
            return d, unsaved
        if not saved:
            return d, []
        if on_reread is not None:
            on_reread()
        deps.refresh_files([package_file_or_none(p) for p in saved])
        d = deps.collect(roots)
    return d, sorted(name for name, _p in dirty_packages(d["game"])) or []


def _direct_deps(pkg, is_pcg=False):
    """Direct hard deps of one package, split into (game, engine).

    For a PCG package "engine" also holds its /PCG/ references and the soft
    ones into /Engine/ and /PCG/ - everything a clean graph may still point
    at, recorded so the detail panel can show it (SPEC F9)."""
    engine_like = ("/Engine/", config.PCG_MOUNT) if is_pcg else ("/Engine/",)
    game, engine = [], set()
    for d in deps.hard_dependencies(pkg):
        if d.startswith(engine_like):
            engine.add(d)
        elif d.startswith("/Game/"):
            game.append(d)
        # /Script/ ignored; other mounts already blocked by collect()
    if is_pcg:
        engine.update(d for d in deps.soft_dependencies(pkg)
                      if d.startswith(engine_like))
    return sorted(game), sorted(engine)


def analyze(root_packages, deps_as_roots=False):
    """Shared preview/commit pass (SPEC F1 steps 1-5).

    deps_as_roots: when True, every auto-collected dependency is marked as a
    root too, so the whole closure shows in the default browse view without a
    second manual upload (SPEC F1 option, 2026-07-14).

    Returns {"ok", "errors", "roots", "items"}; items only when ok.
    Item: {package, class, is_root, selected, status: new|same|conflict, size,
           sha256 (the project file's digest the binding was taken from -
                   commit() builds the meta from it and checks staging
                   against it),
           referrers (library entries affected, conflict only),
           pcg, required_plugins (SPEC F9; empty for anything not PCG)}.

    selected: the user picked this one in the Content Browser, as opposed to
    Kura collecting it around them. Separate from is_root because
    deps_as_roots turns is_root on for the whole closure - the preview dialog
    needs "what did I actually ask for" and would lose it (2026-08-23).
    """
    store.require_library_root()
    roots = [str(p) for p in root_packages]
    picked = set(roots)  # membership test per closure entry, not per root
    errors = []

    # 1. root type whitelist
    for pkg in roots:
        cls = deps.primary_class(pkg)
        if cls not in config.ROOT_CLASSES:
            errors.append(
                "%s: class %s cannot be sent to Kura as a root asset. This "
                "version collects StaticMesh / Material / Material Instance / "
                "Texture / PCG Graph; other types (SkeletalMesh, Blueprint, "
                "Niagara, ...) are on the roadmap - see the project page"
                % (pkg, cls))
    if errors:
        return {"ok": False, "errors": errors, "roots": roots, "items": []}

    # 2-3. redirector fixup, collect the closure over a registry view refreshed
    #      for THIS batch, save any member with unsaved edits, then re-collect
    #      so the graph reflects what is on disk (SPEC 8: save before compare).
    #      Everything here used to run outside a Reporter, so the editor simply
    #      froze until the compare loop started (2026-08-09).
    with progress.Reporter("Kura: reading the selection") as report:
        report(1, 4, "Fixing up redirectors")
        left = fixup_redirectors()
        report(2, 4, "Collecting dependencies")
        d = deps.collect_fresh(roots, package_file_or_none)
        report(3, 4, "Saving modified assets")
        d, unsaved = _settle_dirty(roots, d, lambda: report(
            4, 4, "Re-reading saved assets"))
        if unsaved:
            # Stop the batch here: everything after compares and copies the
            # files on disk, which do not hold these edits (review 05).
            return {"ok": False, "roots": roots, "items": [], "errors": [
                "Could not save %d modified asset(s), so the library would "
                "get the version on disk instead of your edits - nothing was "
                "sent. Check the Output Log for why (a read-only file or a "
                "source control lock is the usual cause), save them, then "
                "send again: %s" % (len(unsaved), ", ".join(unsaved))]}

    # A redirector that survived the fixup (the report window was cancelled,
    # a referencer failed to save, or no editor UI to run it in) would
    # otherwise travel into the library as an entry of its own. Stop and say
    # what to do instead.
    if left:
        errors.append(
            "Fix Up Redirectors could not clear %d redirector(s) under %s: %s"
            " - right-click the folder in the Content Browser, choose Fix Up"
            " Redirectors, check the Output Log for why any remain, then"
            " send again" % (len(left), config.LIB_PREFIX, ", ".join(left)))

    if d["other"]:
        errors.append(
            "Dependencies outside /Game and /Engine are not supported: %s"
            % d["other"])

    class_paths = {pkg: deps.class_path(pkg) for pkg in d["game"]}
    classes = {pkg: cp[1] for pkg, cp in class_paths.items()}

    # PCG graphs go in without content (SPEC F9): every PCG package in the
    # closure - subgraphs included - is held to the clean rule, and the code
    # modules it uses become the plugins an import will require.
    pcg_packages = sorted(p for p, cp in class_paths.items()
                          if cp[0] == config.PCG_SCRIPT_PACKAGE)
    plugins = {}
    if pcg_packages:
        errors += pcg.clean_errors(pcg_packages)
        for pkg in pcg_packages:
            plugins[pkg], plugin_errors = pcg.required_plugins(pkg)
            errors += plugin_errors

    # 4. placement validation (SPEC 5.4): block, never move. Since 2026-08-10
    #    that is only "under the stable prefix" - folder layout is the user's
    #    (Q24), and classification lives in collections (F8).
    for pkg in d["game"]:
        err = store.placement_error(pkg)
        if err:
            if deps.is_redirector(pkg):
                err += " [redirector]"
            errors.append(err)
    if errors:
        return {"ok": False, "errors": errors, "roots": roots, "items": []}

    # 5. compare with the library (hashes every incoming file the library
    #    already holds - the slow part of a big upload, so it reports per
    #    asset). A size mismatch settles the comparison without reading the
    #    file at all; the hash it did compute rides along in the item so
    #    commit() does not read the same file a second time.
    items = []
    game = sorted(d["game"])
    with progress.Reporter("Kura: checking assets against the library") as report:
        for idx, pkg in enumerate(game, 1):
            report(idx, len(game), pkg)
            src = package_to_file(pkg)
            if not os.path.isfile(src):
                errors.append("Package file missing on disk: %s (%s)" % (src, pkg))
                continue
            size = os.path.getsize(src)
            try:
                # Raises for a meta that is there but damaged or cannot be
                # opened - existing data, never "new" (review 01).
                meta = store.load_meta(pkg)
            except RuntimeError as e:
                errors.append(str(e))
                continue
            if meta is not None:
                # A library written by a newer Kura is read-only to this one
                # (SPEC 5.6): overwriting the entry would drop whatever fields
                # this build does not know about. Blocks the batch here rather
                # than failing halfway through commit().
                schema_error = store.meta_schema_error(meta)
                if schema_error:
                    errors.append(schema_error)
                    continue
            # File and meta must agree on whether this path is taken (review
            # 01, 2026-11-21) - see store.unregistered_file_error. An
            # unregistered library file identical to the one being sent is
            # what an interrupted upload leaves; registering it loses nothing.
            sha = None
            lib_file = store.tree_file(pkg)
            if os.path.lexists(lib_file):
                if meta is None:
                    if (not os.path.isfile(lib_file)
                            or os.path.getsize(lib_file) != size):
                        errors.append(store.unregistered_file_error(pkg))
                        continue
                    sha = store.sha256_of(src)
                    slot_error = store.new_slot_error(pkg, sha)
                    if slot_error:
                        errors.append(slot_error)
                        continue
            elif meta is not None:
                errors.append(store.missing_file_error(pkg))
                continue
            if meta is None:
                status, referrers = "new", []
            else:
                if "size" in meta and meta["size"] != size:
                    same = False  # different size -> different content
                else:
                    sha = store.sha256_of(src)
                    same = meta["sha256"] == sha
                if same and store.sha256_of(lib_file) != meta["sha256"]:
                    # "Identical" to a meta whose file has drifted would
                    # leave the damage in place and call it fine (review 04).
                    errors.append(
                        "%s: the library file does not match its metadata "
                        "(changed or damaged) - run Verify Library, restore "
                        "or delete the entry, then send again: %s"
                        % (pkg, lib_file))
                    continue
                # A conflict's referrers are filled in after the loop, all in
                # one lookup (PERF-024) - one connection per conflict before.
                status, referrers = ("same" if same else "conflict"), []
            items.append({
                "package": pkg,
                "class": classes[pkg],
                "is_root": deps_as_roots or pkg in picked,
                "selected": pkg in picked,
                "status": status,
                "size": size,
                # Filled in by _binding() for every item since FIX-023: the
                # digest the binding was taken from, reused by commit().
                "sha256": sha,
                "referrers": referrers,
                "pcg": pkg in plugins,
                "required_plugins": plugins.get(pkg, []),
            })
    if errors:
        return {"ok": False, "errors": errors, "roots": roots, "items": []}
    conflicts = [i for i in items if i["status"] == "conflict"]
    if conflicts:
        refs = library.referrers_of_many(i["package"] for i in conflicts)
        for item in conflicts:
            item["referrers"] = refs[item["package"]]
    # After the referrers: the binding includes them.
    return {"ok": True, "errors": [], "roots": roots, "items": items,
            "binding": _binding(items, deps_as_roots)}


def _binding(items, deps_as_roots):
    """Fingerprint of a Send preview (review 02): per member the status, the
    project file's size and SHA-256, the library meta's hash and root flag,
    whether the user picked it and the referrers shown - a file saved again
    after the preview, an entry updated by someone else or a new closure
    member all change it."""
    rows = []
    for item in items:
        src = package_file_or_none(item["package"])
        stat = os.stat(src) if src else None
        try:
            meta = store.load_meta(item["package"])
        except RuntimeError:
            meta = None
        # Not item["is_root"] / deps_as_roots: the dialog's own "Mark
        # Dependencies as Roots" checkbox may change those after the preview.
        # The actual bytes, new entries included: size + mtime miss a
        # same-length edit whose mtime was put back (B review 1).
        sha = item.get("sha256") or (store.sha256_of(src) if src else None)
        # Kept in the item: commit() builds the meta from this exact digest
        # and checks the staged copy against it, so bytes changed after the
        # binding was taken can never be staged under it (B final review).
        item["sha256"] = sha
        rows.append([item["package"], item["status"], item["size"],
                     stat.st_size if stat else None, sha,
                     meta["sha256"] if meta else None,
                     bool(meta and meta.get("is_root")),
                     bool(item.get("selected")),
                     sorted(item.get("referrers") or [])])
    return store.binding_of("send", None, rows)


@library.locked
def commit(root_packages, decisions=None, deps_as_roots=False, add_tags=None,
           collection="", binding=None):
    """Apply an ingest (SPEC F1 steps 6-7).

    decisions: {package: "update" | "keep"} for every conflict item
    ("update" archives the library version first; "keep" skips the upload).
    deps_as_roots: mark auto-collected dependencies as roots too (SPEC F1).
    add_tags: batch tags unioned into NEW and UPDATED entries only - "same"
    entries keep their tags, so a shared master in the closure never picks up
    a source tag by accident (SPEC F1, 2026-07-17).
    collection: optional collection id to file this batch under (SPEC F8).
    Applies to the packages the user actually selected, whatever their status
    - re-sending an entry that is already identical is still a filing
    instruction - and never to auto-collected dependencies, which would drag
    a shared master into an unrelated collection.
    Returns {"ok", "added", "updated", "skipped", "errors"}.
    """
    decisions = dict(decisions or {})
    batch_tags = {str(t).strip() for t in (add_tags or []) if str(t).strip()}
    a = analyze(root_packages, deps_as_roots)
    if not a["ok"]:
        return {"ok": False, "errors": a["errors"],
                "added": [], "updated": [], "skipped": []}
    # Decisions were made against the dialog's preview (FIX-023 review 02);
    # one-shot callers pass no binding.
    if binding is not None and binding != a.get("binding"):
        return {"ok": False, "stale": True, "added": [], "updated": [],
                "skipped": [], "errors": [store.STALE_MESSAGE]}

    conflicts = [i["package"] for i in a["items"] if i["status"] == "conflict"]
    undecided = [p for p in conflicts if decisions.get(p) not in ("update", "keep")]
    if undecided:
        return {"ok": False, "added": [], "updated": [], "skipped": [],
                "errors": ["No update/keep decision for conflict(s): %s" % undecided]}

    ever = engine_version()
    project = str(unreal.SystemLibrary.get_game_name())
    added, updated, skipped, kept = [], [], [], []

    # Plan: build the new meta for every incoming item without touching the
    # library yet. "same" only gets its root promotion, which never rewrites
    # a tree file - and is applied only once staging has passed (review 16).
    # "keep" (Ignore) is the user declining this version: it is skipped and
    # neither promoted nor filed.
    plan = []  # (item, meta)
    promoted = []  # metas changed without a file write (root promotion)
    to_promote = []
    # Write lock checked and the write marked pending before the first meta
    # or file changes; cleared only once the index rows are in (FIX-023
    # review 06). A "database is locked" now stops here, with nothing placed.
    pending = library.begin_pending()
    for item in a["items"]:
        pkg = item["package"]
        src = package_to_file(pkg)

        if decisions.get(pkg) == "keep" and item["status"] == "conflict":
            skipped.append(pkg)
            kept.append(pkg)
            continue
        if item["status"] == "same":
            skipped.append(pkg)
            # actively ingesting an existing entry promotes it to root (SPEC 3)
            if item["is_root"]:
                meta = store.load_meta(pkg)
                if meta and not meta.get("is_root"):
                    meta["is_root"] = True
                    to_promote.append(meta)
            continue

        hard, engine = _direct_deps(pkg, item["pcg"])
        # analyze() just hashed this file unless it settled the comparison on
        # size alone; either way the file is read at most once per commit.
        sha = item.get("sha256") or store.sha256_of(src)
        if item["status"] == "conflict":  # decision == "update"
            old = store.load_meta(pkg)
            meta = store.new_meta(pkg, item["class"], sha,
                                  item["size"], ever, project,
                                  item["is_root"] or old.get("is_root"),
                                  hard, engine, item["required_plugins"])
            # identity survives an update: keep first-ingest time, tags, notes,
            # and the filing - an update replaces the version, not where the
            # user put it (collections were dropped here until 2026-10-07)
            meta["ingested_at"] = old.get("ingested_at", meta["ingested_at"])
            meta["tags"] = old.get("tags", [])
            meta["notes"] = old.get("notes", "")
            meta["collections"] = old.get("collections", [])
        else:  # new
            meta = store.new_meta(pkg, item["class"], sha,
                                  item["size"], ever, project,
                                  item["is_root"], hard, engine,
                                  item["required_plugins"])
        if batch_tags:
            meta["tags"] = sorted(set(meta["tags"]) | batch_tags)
        plan.append((item, meta))

    # Stage: copy every incoming file next to its destination first, so a
    # copy failure (file lock, network drive, disk full) aborts the whole
    # batch before anything is archived - the library stays untouched.
    # Staging names are private (unique, created by this call), and each
    # staged copy must hash to the sha256 its meta will record - a source
    # changed after hashing never lands as an entry that is already drifted
    # (review 04 / 05).
    staged = []  # tmp paths, parallel to plan
    try:
        with progress.Reporter("Kura: copying assets into the library") as report:
            for idx, (item, meta) in enumerate(plan, 1):
                report(idx, len(plan), item["package"])
                dst = store.tree_file(item["package"])
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                tmp = store.stage_copy(package_to_file(item["package"]), dst)
                staged.append(tmp)
                if (os.path.getsize(tmp) != meta["size"]
                        or store.sha256_of(tmp) != meta["sha256"]):
                    raise OSError(
                        "%s changed while it was being sent (its bytes no "
                        "longer match what was checked) - save it and send "
                        "again" % item["package"])
    except OSError as e:
        _cleanup_staging(staged)
        library.end_pending(pending)  # nothing was written (review 16)
        return {"ok": False, "added": [], "updated": [], "skipped": skipped,
                "errors": ["Staging copy failed - the library was not "
                           "modified: %s" % e]}

    # Last look before anything is published (review 01): a slot planned as
    # new must still be free - save_meta() would otherwise replace a meta
    # that appeared after analyze() read the slot, without archiving it.
    taken = [err for err in (store.new_slot_error(item["package"],
                                                  meta["sha256"])
                             for item, meta in plan if item["status"] == "new")
             if err]
    if taken:
        _cleanup_staging(staged)
        library.end_pending(pending)
        return {"ok": False, "added": [], "updated": [], "skipped": skipped,
                "errors": ["Upload stopped before changing the library:"]
                + taken}

    # Staging passed: now the root promotions (review 16). A failure here
    # stops before any file is published: staging is removed, and the
    # promotions that did land are indexed and reported (B review 1).
    try:
        for meta in to_promote:
            store.save_meta(meta)
            promoted.append(meta)
    except OSError as e:
        _cleanup_staging(staged)
        library.update_entries(promoted)
        library.end_pending(pending)
        done = [m["package"] for m in promoted]
        return {"ok": False, "added": [], "updated": [], "skipped": skipped,
                "promoted": done,
                "errors": ["Upload stopped before any asset was placed: "
                           "setting %s as a root failed (%s)."
                           % (to_promote[len(promoted)]["package"], e)]
                + (["Already set as roots: %s" % ", ".join(done)]
                   if done else [])}

    # Commit: archive the old version, then rename the staged copy into
    # place (same volume, so a rename is cheap and near-atomic). A new slot
    # is taken without replacing anything, metadata included (review 05);
    # only an identical unregistered file (interrupted upload) is replaced.
    archive_batch = None
    try:
        for (item, meta), tmp in zip(plan, staged):
            pkg = item["package"]
            tree = store.tree_file(pkg)
            if item["status"] == "conflict":
                archive_batch = store.archive([pkg], batch_dir=archive_batch)
                # The slot was just emptied: anything appearing in it now
                # fails the rename rather than being overwritten (B review 1).
                store.rename_no_replace(tmp, tree)
                store.save_meta(meta, replace=False)
            else:
                slot_error = store.new_slot_error(pkg, meta["sha256"])
                if slot_error:  # taken in the moment since the check above
                    raise OSError(slot_error)
                if os.path.lexists(tree):
                    # The identical file an interrupted upload left: it
                    # stays in place, our copy goes (B review 1).
                    os.remove(tmp)
                else:
                    store.rename_no_replace(tmp, tree)
                store.save_meta(meta, replace=False)
            (updated if item["status"] == "conflict" else added).append(pkg)
    except OSError as e:
        _cleanup_staging(staged)
        library.rebuild_index()
        library.end_pending(pending)  # the rebuild shows what landed
        errors =["Ingest interrupted after %d of %d file(s): %s"
                  % (len(added) + len(updated), len(plan), e)]
        if archive_batch:
            errors.append("Archived library versions are in: %s" % archive_batch)
        return {"ok": False, "errors": errors, "added": added,
                "updated": updated, "skipped": skipped}

    # Only the rows this batch wrote. A full rebuild_index() here re-read
    # every meta file in the library and recreated four tables to register one
    # upload - 1.31 s at 10,833 entries whether the batch held one asset or a
    # thousand (measured 2026-08-23). An ingest only ever adds or replaces
    # entries, so nothing can be left stale by updating just these; the full
    # rebuild stays on the interrupted path above, where what landed is not
    # known.
    library.update_entries([meta for _item, meta in plan] + promoted)
    library.end_pending(pending)

    # File the batch (F8). After the index update, so membership lands on
    # entries that are already registered. A filing problem must not fail an
    # upload whose files are already safely in the library - report and move on.
    filed, filing_error = [], ""
    if collection:
        try:
            # Not an Ignored conflict: the user declined that version, and
            # filing it would change the entry anyway (review 16).
            filed = catalog.assign(
                [p for p in a["roots"] if store.exists(p) and p not in kept],
                collection)["changed"]
        except (RuntimeError, ValueError) as e:
            # Returned as well as logged: the panel shows it next to the
            # success notice, the way a .kurapack import reports
            # collections.error (R1, 2026-11-17).
            filing_error = str(e)
            unreal.log_warning("Kura: assets were uploaded but could not be "
                               "added to the collection: %s" % e)

    # Never render a thumbnail from a project file the user chose to KEEP out
    # of the library - it differs from the library version by definition.
    # Its stale cache entry goes too. The whole batch, kept items included,
    # feeds the reuse key: they are part of what the renders see.
    _forget_thumbnails(kept)
    _export_thumbnails([i for i in a["items"] if i["package"] not in kept],
                       batch=a["items"])
    unreal.log("Kura: ingest done - added %d, updated %d, skipped %d"
               % (len(added), len(updated), len(skipped)))
    return {"ok": True, "errors": [], "added": added, "updated": updated,
            "skipped": skipped, "kept": kept, "filed": filed,
            "promoted": [m["package"] for m in promoted],
            "filing_error": filing_error}
