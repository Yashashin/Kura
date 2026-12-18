"""Kura configuration (SPEC F5).

Defaults can be overridden by %APPDATA%/Kura/config.json and by the
KURA_LIBRARY_ROOT environment variable (used by tests). No unreal imports
here - this module must stay usable outside the editor.
"""
import contextlib
import json
import os
import tempfile


def default_library_root():
    """Where a fresh install puts the library: <user>\\Documents\\Kura Library.
    The user picks/confirms this on first run (no config.json yet) and can
    change it later in Settings."""
    home = os.environ.get("USERPROFILE") or os.path.expanduser("~")
    return os.path.join(home, "Documents", "Kura Library")


def config_file_exists():
    """True once the user has saved settings at least once. Absence of this
    file is how the panel detects a first run (SPEC F5)."""
    return os.path.isfile(CONFIG_FILE)


_DEFAULTS = {
    "library_root": default_library_root(),
    "lib_prefix": "/Game/_AssetLib",
    # Empty = render material thumbnails with UE's own default (the sphere),
    # matching the Content Browser. Set a mesh path to preview on that mesh
    # instead (SPEC 7.2).
    "material_preview_mesh": "",
    # Library-PNG camera for material thumbnails (SPEC 7.2). UE's scene
    # thumbnail defaults; tweak here and re-ingest to re-render.
    "thumb_orbit_pitch": -11.25,
    "thumb_orbit_yaw": -157.5,
    "thumb_orbit_zoom": 0.0,
    "thumb_resolution": 256,
    # Browser defaults (SPEC F5, 2026-07-12). tile_size is written back by the
    # panel's tile-size slider; show_dependencies seeds the toolbar toggle
    # (off = only the assets you sent to Kura yourself, SPEC Q10).
    "show_dependencies": 0,
    "tile_size": 150,
    # sort_mode 0 = Name, 1 = Date Added, 2 = Size; sort_ascending applies to
    # whichever key is active (A-Z / oldest / smallest first).
    "sort_mode": 0,
    "sort_ascending": 1,
}

CONFIG_FILE = os.path.join(os.environ.get("APPDATA", ""), "Kura", "config.json")


def _load():
    cfg = dict(_DEFAULTS)
    error = ""
    try:
        # utf-8-sig: Windows Notepad saves UTF-8 with a BOM, which plain
        # "utf-8" hands to json.load as a stray character - ValueError, the
        # whole file ignored, and Kura silently back on the default library
        # root (2026-11-04). Kura itself still writes without a BOM.
        with open(CONFIG_FILE, encoding="utf-8-sig") as f:
            loaded = json.load(f)
        if not isinstance(loaded, dict):
            raise ValueError("not a JSON object")
        cfg.update(loaded)
    except FileNotFoundError:
        pass  # first run: the defaults are the settings
    except (OSError, ValueError) as e:
        # Reported, not silently replaced by the default library (FIX-023
        # review 23): reload_config() fails with this, and a panel pinned
        # to the real library refuses to act on the default one.
        error = "Kura settings could not be read (%s): %s" % (e, CONFIG_FILE)
    globals()["CONFIG_ERROR"] = error
    if os.environ.get("KURA_LIBRARY_ROOT"):
        cfg["library_root"] = os.environ["KURA_LIBRARY_ROOT"]
    return cfg


def _apply(cfg):
    """Set the module-level constants from a config dict. Other kura modules
    read these as attributes at call time, so reload() takes effect without
    restarting the editor."""
    g = globals()
    g["_CFG"] = cfg
    g["LIBRARY_ROOT"] = cfg["library_root"]
    # Stable path prefix (SPEC 5.5). Library assets live under this path in
    # EVERY project, so ingest/import are plain file copies with no fixup.
    g["LIB_PREFIX"] = cfg["lib_prefix"]
    # Single asset tree (SPEC 5.1): Library\Content\_AssetLib mirror.
    g["TREE_DIR"] = os.path.join(
        cfg["library_root"], "Content", *cfg["lib_prefix"].strip("/").split("/")[1:])
    # Per-asset meta json + thumbnail PNG mirror, parallel to the tree (SPEC 5.2).
    g["META_DIR"] = os.path.join(cfg["library_root"], "Meta")
    # Virtual classification tree (SPEC F8). Membership itself lives in each
    # asset's meta json; this file only defines the collections.
    g["COLLECTIONS_FILE"] = os.path.join(cfg["library_root"], "Meta",
                                         "collections.json")
    # Safety net for overwritten/deleted entries (SPEC 5.1); cleared manually.
    g["ARCHIVE_DIR"] = os.path.join(cfg["library_root"], "_archive")
    g["DB_PATH"] = os.path.join(cfg["library_root"], "library.db")
    # Preview mesh for material thumbnails in the LIBRARY PNGs only; project
    # assets keep their default sphere thumbnails (SPEC 7.2, 2026-07-12).
    g["MATERIAL_PREVIEW_MESH"] = cfg["material_preview_mesh"]
    g["THUMB_ORBIT_PITCH"] = float(cfg["thumb_orbit_pitch"])
    g["THUMB_ORBIT_YAW"] = float(cfg["thumb_orbit_yaw"])
    g["THUMB_ORBIT_ZOOM"] = float(cfg["thumb_orbit_zoom"])
    g["THUMB_RESOLUTION"] = int(cfg["thumb_resolution"])


def reload():
    """Re-read config.json (after the F5 settings dialog saved it)."""
    _apply(_load())


@contextlib.contextmanager
def scoped_root(root):
    """Act on `root` for the duration of the block, then put the settings
    back exactly - nothing is written to config.json (C review 1)."""
    saved = dict(_CFG)
    error = CONFIG_ERROR
    _apply(dict(saved, library_root=str(root)))
    try:
        yield
    finally:
        _apply(saved)
        globals()["CONFIG_ERROR"] = error


def settings_error(root, prefix):
    """"" if a library root / prefix may be saved from Settings, else why not
    (FIX-023 C review 2). Checks only - never creates anything: a folder
    that does not exist yet is fine (SPEC F5: the library is created by the
    explicit setup flow, not by Settings)."""
    root = str(root).strip()
    if not root:
        return "The library folder is empty."
    if os.name == "nt":
        drive, rest = os.path.splitdrive(root)
        absolute = bool(drive) and rest[:1] in ("\\", "/")
    else:
        absolute = os.path.isabs(root)
    if not absolute:
        return ("The library folder must be a full path with a drive (e.g. "
                "D:\\Kura Library), not %s." % root)
    if os.path.exists(root) and not os.path.isdir(root):
        return "The library folder points at a file, not a folder: %s" % root
    if os.path.isdir(root):
        try:
            fd, probe = tempfile.mkstemp(prefix=".kura-write-check.",
                                         dir=root)
            os.close(fd)
            os.remove(probe)
        except OSError as e:
            return ("Kura cannot write to the library folder %s (%s)."
                    % (root, e.strerror or e))
    prefix = str(prefix)
    parts = prefix.split("/")
    if (not prefix.startswith("/Game/") or "\\" in prefix
            or any(p in ("", ".", "..") for p in parts[2:])
            or len(parts) < 3):
        return ("The stable path prefix must be a /Game/ folder path such as "
                "/Game/_AssetLib (no trailing slash), not %r." % prefix)
    return ""


def normalize_root(root):
    return os.path.normcase(os.path.abspath(str(root)))


def library_identity():
    """(normalized root, prefix) of the library every call now acts on -
    KURA_LIBRARY_ROOT included. What previews, bindings and the panel pin
    are tied to (FIX-023 review 01)."""
    return normalize_root(LIBRARY_ROOT), LIB_PREFIX


_apply(_load())

META_SCHEMA_VERSION = 2

# Files under Meta/ that are NOT per-asset meta and must be skipped by the
# mirror walk. Keep in sync with KuraLibrary::LoadEntries.
RESERVED_META_FILES = ("collections.json",)

# Classes the user may actively ingest as roots (SPEC 5.4). Everything else
# may still enter as a collected dependency (Q13).
#
# Folder placement is otherwise unconstrained since 2026-08-10 (Q24): the old
# fixed type roots (StaticMeshes/Materials/Textures/Others) are gone, the
# browser groups by class instead, and organisation lives in collections
# (SPEC F8). Ingest validates only "under LIB_PREFIX" + this whitelist.
ROOT_CLASSES = {
    "StaticMesh",
    "Material",
    "MaterialInstanceConstant",
    "Texture2D",
    "TextureCube",
    "Texture2DArray",
    "PCGGraph",
    "PCGGraphInstance",
}

# PCG graphs (SPEC F9, 2026-10-07): the library takes PCG logic, never content.
# A PCG asset is one whose class lives in the PCG module; /PCG/ is the plugin's
# own content (built-in subgraphs, template meshes), present wherever the plugin
# is enabled, so a PCG package may reference it the way anything may reference
# /Engine/.
PCG_ROOT_CLASSES = ("PCGGraph", "PCGGraphInstance")
PCG_SCRIPT_PACKAGE = "/Script/PCG"
PCG_MOUNT = "/PCG/"
PCG_PLUGIN = "PCG"
