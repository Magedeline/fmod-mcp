"""
FMOD Studio MCP Server
Provides tools to read, modify, live-reload, repair, and version-control an
FMOD Studio project by directly manipulating the XML Metadata files.

Works with any FMOD Studio project. Place fmod_mcp/ inside your FMOD project
root (next to the .fspro file) and run server.py.
"""

import json
import os
import re
import shutil
import subprocess
import time
import uuid
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any
from xml.etree import ElementTree as ET

try:
    from mcp.server import Server
    from mcp.server.stdio import stdio_server
    from mcp import types
except ImportError:
    raise ImportError("Install the 'mcp' package: pip install mcp")

# ---------------------------------------------------------------------------
# Configuration – derive PROJECT_ROOT from the .fspro file so the server works
# correctly regardless of how Python resolves __file__ on Windows.
# ---------------------------------------------------------------------------

def _find_project_root() -> Path:
    """Walk upward from cwd (for pip installs) and then from this file."""
    # When installed via pip the package lives in site-packages, so try cwd first.
    candidate = Path.cwd().resolve()
    for _ in range(6):
        if list(candidate.glob("*.fspro")):
            return candidate
        candidate = candidate.parent

    # Fallback for the old "copy fmod_mcp/ into project" workflow.
    candidate = Path(__file__).resolve().parent
    for _ in range(6):
        if list(candidate.glob("*.fspro")):
            return candidate
        candidate = candidate.parent

    # Ultimate fallback: parent of fmod_mcp/
    return Path(__file__).resolve().parent.parent

PROJECT_ROOT = _find_project_root()
METADATA_ROOT = PROJECT_ROOT / "Metadata"
GUIDS_FILE = PROJECT_ROOT / "GUIDs.txt"
FSPRO_FILE = next(PROJECT_ROOT.glob("*.fspro"), PROJECT_ROOT / "project.fspro")
SERIALIZATION_MODEL = "Studio.01.10.00"

# Classes whose objects should be indexed
_INDEXED_CLASSES = {
    "Event", "EventFolder", "MasterEventFolder",
    "Bank", "BankFolder", "MasterBankFolder",
    "MixerGroup", "MixerReturn", "MixerMaster", "VCA",
    "Mixer",
    "Snapshot", "SnapshotGroup",
    "ParameterPreset", "ParameterPresetFolder",
    "EffectPreset", "EffectPresetFolder",
    "Asset", "AudioFile",
    "Platform", "EncodingSetting",
    "WorkspaceVersion", "Workspace",
}

app = Server("fmod-mcp")

# ---------------------------------------------------------------------------
# XML helpers
# ---------------------------------------------------------------------------

def _parse_xml(path: Path) -> ET.Element:
    tree = ET.parse(path)
    return tree.getroot()


def _write_xml(root: ET.Element, path: Path) -> None:
    tree = ET.ElementTree(root)
    ET.indent(tree, space="    ")
    with open(path, "w", encoding="utf-8") as f:
        f.write('<?xml version="1.0" encoding="UTF-8"?>\n')
        f.write(ET.tostring(root, encoding="unicode"))
        f.write("\n")


def _new_guid() -> str:
    return "{" + str(uuid.uuid4()) + "}"


def _make_objects_root() -> ET.Element:
    root = ET.Element("objects")
    root.set("serializationModel", SERIALIZATION_MODEL)
    return root


def _get_prop(obj: ET.Element, name: str) -> str | None:
    node = obj.find(f"property[@name='{name}']/value")
    return node.text if node is not None else None


def _set_prop(obj: ET.Element, name: str, value: str) -> None:
    prop = obj.find(f"property[@name='{name}']")
    if prop is None:
        prop = ET.SubElement(obj, "property")
        prop.set("name", name)
    val = prop.find("value")
    if val is None:
        val = ET.SubElement(prop, "value")
    val.text = value


def _get_rel(obj: ET.Element, name: str) -> str | None:
    node = obj.find(f"relationship[@name='{name}']/destination")
    return node.text if node is not None else None


def _set_rel(obj: ET.Element, name: str, dest: str) -> None:
    rel = obj.find(f"relationship[@name='{name}']")
    if rel is None:
        rel = ET.SubElement(obj, "relationship")
        rel.set("name", name)
    dst = rel.find("destination")
    if dst is None:
        dst = ET.SubElement(rel, "destination")
    dst.text = dest


# ---------------------------------------------------------------------------
# Index builder
# ---------------------------------------------------------------------------

class FmodIndex:
    """In-memory index of all metadata objects keyed by GUID."""

    def __init__(self):
        self.objects: dict[str, dict[str, Any]] = {}
        self._built = False

    def build(self) -> None:
        self.objects.clear()
        for xml_file in METADATA_ROOT.rglob("*.xml"):
            try:
                root = _parse_xml(xml_file)
            except ET.ParseError:
                continue
            for obj in root.findall("object"):
                guid = obj.get("id")
                if not guid:
                    continue
                cls = obj.get("class", "")
                if cls not in _INDEXED_CLASSES:
                    continue
                name = _get_prop(obj, "name")
                folder_guid = _get_rel(obj, "folder")
                output_guid = _get_rel(obj, "output")
                mixer_guid = _get_rel(obj, "mixer")
                self.objects[guid] = {
                    "class": cls,
                    "name": name,
                    "folder": folder_guid,
                    "output": output_guid,
                    "mixer": mixer_guid,
                    "file": str(xml_file),
                }
        self._built = True

    def ensure(self) -> None:
        if not self._built:
            self.build()

    def by_class(self, *classes: str) -> list[dict]:
        self.ensure()
        return [
            {"guid": g, **v}
            for g, v in self.objects.items()
            if v["class"] in classes
        ]

    def get(self, guid: str) -> dict | None:
        self.ensure()
        entry = self.objects.get(guid)
        if entry is None:
            return None
        return {"guid": guid, **entry}

    def resolve_path(self, guid: str, sep: str = "/") -> str:
        """Walk the folder chain upward to build a human-readable event path."""
        self.ensure()
        parts: list[str] = []
        current = guid
        seen: set[str] = set()
        while current and current not in seen:
            seen.add(current)
            entry = self.objects.get(current)
            if entry is None:
                break
            if entry.get("name"):
                parts.append(entry["name"])
            if entry["class"] in ("MasterEventFolder", "MasterBankFolder", "BankFolder"):
                break
            current = entry.get("folder") or ""
        parts.reverse()
        return sep.join(parts) if parts else guid

    def resolve_bus_path(self, guid: str) -> str:
        """Build bus:/vca: path by walking the output chain upward."""
        self.ensure()
        entry = self.objects.get(guid)
        if not entry:
            return guid
        cls = entry["class"]
        if cls == "MixerMaster":
            return "bus:/"
        if cls == "VCA":
            return "vca:/" + (entry.get("name") or guid)
        if cls in ("MixerGroup", "MixerReturn"):
            parts: list[str] = []
            current = guid
            seen: set[str] = set()
            while current and current not in seen:
                seen.add(current)
                e = self.objects.get(current)
                if e is None:
                    break
                if e["class"] == "MixerMaster":
                    break
                if e.get("name") and e["class"] in ("MixerGroup", "MixerReturn"):
                    parts.append(e["name"])
                current = e.get("output") or ""
            parts.reverse()
            return "bus:/" + "/".join(parts)
        return guid

    def resolve_snapshot_path(self, guid: str) -> str:
        self.ensure()
        entry = self.objects.get(guid)
        if not entry or entry["class"] != "Snapshot":
            return guid
        return "snapshot:/" + (entry.get("name") or guid)


INDEX = FmodIndex()


# ---------------------------------------------------------------------------
# Git / source control helpers
# ---------------------------------------------------------------------------

def _git(*args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args],
        cwd=str(PROJECT_ROOT),
        capture_output=True,
        text=True,
        check=check,
    )


def _git_available() -> bool:
    try:
        _git("rev-parse", "--is-inside-work-tree")
        return True
    except (subprocess.CalledProcessError, FileNotFoundError):
        return False


# ---------------------------------------------------------------------------
# Live reload helper
# ---------------------------------------------------------------------------

def _touch_fspro() -> None:
    """Update the .fspro mtime so FMOD Studio detects a change and reloads."""
    if FSPRO_FILE.exists():
        FSPRO_FILE.touch()


def _live_reload() -> dict:
    if not FSPRO_FILE.exists():
        return {"error": f".fspro file not found: {FSPRO_FILE}"}
    before = FSPRO_FILE.stat().st_mtime
    _touch_fspro()
    after = FSPRO_FILE.stat().st_mtime
    INDEX.build()
    return {
        "status": "ok",
        "fspro": str(FSPRO_FILE),
        "mtime_changed": after != before,
        "objects_indexed": len(INDEX.objects),
        "note": "FMOD Studio will detect the timestamp change and reload the project from disk.",
    }


# ---------------------------------------------------------------------------
# MCP Tool definitions
# ---------------------------------------------------------------------------

@app.list_tools()
async def list_tools() -> list[types.Tool]:
    return [
        types.Tool(
            name="fmod_list_events",
            description=(
                "List all events in the FMOD project. "
                "Optionally filter by folder path substring."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "filter": {
                        "type": "string",
                        "description": "Optional substring to filter event paths (case-insensitive).",
                    }
                },
            },
        ),
        types.Tool(
            name="fmod_get_event",
            description="Get details of a single event by GUID or exact name.",
            inputSchema={
                "type": "object",
                "properties": {
                    "guid": {"type": "string", "description": "Event GUID like {xxxx-...}"},
                    "name": {"type": "string", "description": "Exact event name (searches all events)"},
                },
            },
        ),
        types.Tool(
            name="fmod_rename_event",
            description="Rename an event by GUID. Updates its XML metadata file.",
            inputSchema={
                "type": "object",
                "required": ["guid", "new_name"],
                "properties": {
                    "guid": {"type": "string"},
                    "new_name": {"type": "string"},
                },
            },
        ),
        types.Tool(
            name="fmod_move_event",
            description="Move an event to a different folder by GUID. The folder must already exist.",
            inputSchema={
                "type": "object",
                "required": ["event_guid", "folder_guid"],
                "properties": {
                    "event_guid": {"type": "string"},
                    "folder_guid": {"type": "string"},
                },
            },
        ),
        types.Tool(
            name="fmod_list_folders",
            description="List all event folders (EventFolder + MasterEventFolder) in the project.",
            inputSchema={"type": "object", "properties": {}},
        ),
        types.Tool(
            name="fmod_create_folder",
            description="Create a new EventFolder inside an existing parent folder.",
            inputSchema={
                "type": "object",
                "required": ["name", "parent_guid"],
                "properties": {
                    "name": {"type": "string", "description": "Folder name"},
                    "parent_guid": {"type": "string", "description": "GUID of the parent EventFolder"},
                },
            },
        ),
        types.Tool(
            name="fmod_delete_folder",
            description=(
                "Delete an empty EventFolder. Fails if the folder still contains events or sub-folders."
            ),
            inputSchema={
                "type": "object",
                "required": ["folder_guid"],
                "properties": {
                    "folder_guid": {"type": "string"},
                },
            },
        ),
        types.Tool(
            name="fmod_list_banks",
            description="List all banks in the project.",
            inputSchema={"type": "object", "properties": {}},
        ),
        types.Tool(
            name="fmod_add_bank",
            description="Add a new Bank to the project.",
            inputSchema={
                "type": "object",
                "required": ["name"],
                "properties": {
                    "name": {"type": "string", "description": "Bank name (no spaces recommended)"},
                },
            },
        ),
        types.Tool(
            name="fmod_rename_bank",
            description="Rename a bank by GUID.",
            inputSchema={
                "type": "object",
                "required": ["guid", "new_name"],
                "properties": {
                    "guid": {"type": "string"},
                    "new_name": {"type": "string"},
                },
            },
        ),
        types.Tool(
            name="fmod_delete_bank",
            description="Delete a bank by GUID. Removes its metadata XML file.",
            inputSchema={
                "type": "object",
                "required": ["guid"],
                "properties": {
                    "guid": {"type": "string"},
                },
            },
        ),
        types.Tool(
            name="fmod_list_buses",
            description="List all mixer buses (MixerGroup, MixerReturn, MixerMaster, VCA) with resolved paths.",
            inputSchema={"type": "object", "properties": {}},
        ),
        types.Tool(
            name="fmod_list_snapshots",
            description="List all mixer snapshots in the project.",
            inputSchema={"type": "object", "properties": {}},
        ),
        types.Tool(
            name="fmod_list_parameters",
            description="List all global parameter presets in the project.",
            inputSchema={"type": "object", "properties": {}},
        ),
        types.Tool(
            name="fmod_rebuild_guids",
            description=(
                "Re-generate GUIDs.txt from the current Metadata XML files. "
                "Run this after making structural changes."
            ),
            inputSchema={"type": "object", "properties": {}},
        ),
        types.Tool(
            name="fmod_project_stats",
            description="Return a summary of all object counts in the project.",
            inputSchema={"type": "object", "properties": {}},
        ),
        types.Tool(
            name="fmod_git_status",
            description="Show which Metadata XML files have been modified (requires git).",
            inputSchema={"type": "object", "properties": {}},
        ),
        types.Tool(
            name="fmod_git_diff",
            description="Show the git diff for a specific file or the whole Metadata directory.",
            inputSchema={
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "Relative path inside the project. Omit for full diff.",
                    }
                },
            },
        ),
        types.Tool(
            name="fmod_git_commit",
            description="Stage all changes and create a git commit.",
            inputSchema={
                "type": "object",
                "required": ["message"],
                "properties": {
                    "message": {"type": "string", "description": "Commit message"},
                },
            },
        ),
        types.Tool(
            name="fmod_git_log",
            description="Show the recent git commit history for the project.",
            inputSchema={
                "type": "object",
                "properties": {
                    "limit": {"type": "integer", "description": "Number of commits to show (default 10)", "default": 10},
                },
            },
        ),
        types.Tool(
            name="fmod_snapshot_create",
            description=(
                "Create a timestamped backup snapshot of the entire Metadata directory "
                "inside a .snapshots folder in the project root."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "label": {"type": "string", "description": "Optional label for the snapshot"},
                },
            },
        ),
        types.Tool(
            name="fmod_snapshot_list",
            description="List all local snapshots previously created with fmod_snapshot_create.",
            inputSchema={"type": "object", "properties": {}},
        ),
        types.Tool(
            name="fmod_snapshot_restore",
            description=(
                "Restore the Metadata directory from a previously created snapshot. "
                "The current Metadata directory is automatically backed up before restore."
            ),
            inputSchema={
                "type": "object",
                "required": ["snapshot_name"],
                "properties": {
                    "snapshot_name": {
                        "type": "string",
                        "description": "Name of the snapshot folder (from fmod_snapshot_list)",
                    }
                },
            },
        ),
        types.Tool(
            name="fmod_reload_index",
            description="Force-rebuild the in-memory metadata index (call after external changes).",
            inputSchema={"type": "object", "properties": {}},
        ),
        types.Tool(
            name="fmod_live_reload",
            description=(
                "Trigger a live reload in FMOD Studio by touching the .fspro file. "
                "FMOD Studio detects the timestamp change and reloads the project from disk. "
                "Also rebuilds the in-memory index."
            ),
            inputSchema={"type": "object", "properties": {}},
        ),
        types.Tool(
            name="fmod_repair_structure",
            description=(
                "Scan the project for structural problems: orphaned objects, duplicate GUIDs, "
                "XML parse errors, and missing master folders. "
                "Set auto_fix=true to automatically re-parent orphaned events."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "auto_fix": {
                        "type": "boolean",
                        "description": "If true, automatically re-parent orphaned events to the master folder.",
                    }
                },
            },
        ),
        types.Tool(
            name="fmod_rebuild_structure",
            description=(
                "Full project rebuild: re-scans all Metadata XML, regenerates GUIDs.txt "
                "with correct paths, then triggers a live reload."
            ),
            inputSchema={"type": "object", "properties": {}},
        ),
        types.Tool(
            name="fmod_set_build_output",
            description=(
                "Set the builtBanksOutputDirectory in Workspace.xml so built banks land in the "
                "correct path for your game/mod."
            ),
            inputSchema={
                "type": "object",
                "required": ["path"],
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "Absolute or project-relative path for built banks output.",
                    }
                },
            },
        ),
        types.Tool(
            name="fmod_project_info",
            description=(
                "Return key project information: project root, .fspro path, Metadata path, "
                "GUIDs.txt path, build output directory, serialization model, and object counts."
            ),
            inputSchema={"type": "object", "properties": {}},
        ),
    ]


# ---------------------------------------------------------------------------
# Tool implementations
# ---------------------------------------------------------------------------

@app.call_tool()
async def call_tool(name: str, arguments: dict) -> list[types.TextContent]:
    try:
        result = _dispatch(name, arguments)
    except Exception as exc:
        result = {"error": str(exc)}
    return [types.TextContent(type="text", text=json.dumps(result, indent=2, ensure_ascii=False))]


def _dispatch(name: str, args: dict) -> Any:
    match name:
        case "fmod_list_events":
            return _list_events(args.get("filter", ""))
        case "fmod_get_event":
            return _get_event(args.get("guid"), args.get("name"))
        case "fmod_rename_event":
            return _rename_object(args["guid"], args["new_name"], "Event")
        case "fmod_move_event":
            return _move_event(args["event_guid"], args["folder_guid"])
        case "fmod_list_folders":
            return _list_folders()
        case "fmod_create_folder":
            return _create_folder(args["name"], args["parent_guid"])
        case "fmod_delete_folder":
            return _delete_folder(args["folder_guid"])
        case "fmod_list_banks":
            return _list_banks()
        case "fmod_add_bank":
            return _add_bank(args["name"])
        case "fmod_rename_bank":
            return _rename_object(args["guid"], args["new_name"], "Bank")
        case "fmod_delete_bank":
            return _delete_object_file(args["guid"])
        case "fmod_list_buses":
            return _list_buses()
        case "fmod_list_snapshots":
            return _list_snapshots()
        case "fmod_list_parameters":
            return _list_parameters()
        case "fmod_rebuild_guids":
            return _rebuild_guids()
        case "fmod_project_stats":
            return _project_stats()
        case "fmod_git_status":
            return _git_status()
        case "fmod_git_diff":
            return _git_diff(args.get("path", ""))
        case "fmod_git_commit":
            return _git_commit(args["message"])
        case "fmod_git_log":
            return _git_log(args.get("limit", 10))
        case "fmod_snapshot_create":
            return _snapshot_create(args.get("label", ""))
        case "fmod_snapshot_list":
            return _snapshot_list()
        case "fmod_snapshot_restore":
            return _snapshot_restore(args["snapshot_name"])
        case "fmod_reload_index":
            INDEX.build()
            return {"status": "ok", "objects_indexed": len(INDEX.objects)}
        case "fmod_live_reload":
            return _live_reload()
        case "fmod_repair_structure":
            return _repair_structure(args.get("auto_fix", False))
        case "fmod_rebuild_structure":
            return _rebuild_structure()
        case "fmod_set_build_output":
            return _set_build_output(args["path"])
        case "fmod_project_info":
            return _project_info()
        case _:
            return {"error": f"Unknown tool: {name}"}


# ---------------------------------------------------------------------------
# Event tools
# ---------------------------------------------------------------------------

def _list_events(filt: str) -> list[dict]:
    INDEX.ensure()
    results = []
    for guid, entry in INDEX.objects.items():
        if entry["class"] != "Event":
            continue
        folder_guid = entry.get("folder") or ""
        folder_path = INDEX.resolve_path(folder_guid) if folder_guid else ""
        full_path = f"{folder_path}/{entry['name']}" if folder_path else entry["name"] or guid
        if filt and filt.lower() not in full_path.lower():
            continue
        results.append({"guid": guid, "name": entry["name"], "path": full_path, "file": entry["file"]})
    results.sort(key=lambda x: x["path"])
    return results


def _get_event(guid: str | None, name: str | None) -> dict:
    INDEX.ensure()
    if guid:
        entry = INDEX.get(guid)
        if not entry or entry["class"] != "Event":
            return {"error": f"Event not found: {guid}"}
    elif name:
        matches = [
            (g, v) for g, v in INDEX.objects.items()
            if v["class"] == "Event" and v.get("name") == name
        ]
        if not matches:
            return {"error": f"No event named '{name}'"}
        if len(matches) > 1:
            return {"error": f"Multiple events named '{name}'", "guids": [m[0] for m in matches]}
        guid, v = matches[0]
        entry = {"guid": guid, **v}
    else:
        return {"error": "Provide either guid or name"}

    folder_path = INDEX.resolve_path(entry.get("folder") or "")
    return {
        "guid": entry["guid"],
        "name": entry["name"],
        "folder_guid": entry.get("folder"),
        "folder_path": folder_path,
        "file": entry["file"],
    }


# ---------------------------------------------------------------------------
# Generic rename / move
# ---------------------------------------------------------------------------

def _rename_object(guid: str, new_name: str, expected_class: str) -> dict:
    INDEX.ensure()
    entry = INDEX.get(guid)
    if not entry:
        return {"error": f"Object not found: {guid}"}
    if entry["class"] != expected_class:
        return {"error": f"Object {guid} is a {entry['class']}, not a {expected_class}"}

    file_path = Path(entry["file"])
    root = _parse_xml(file_path)
    obj = root.find(f"object[@id='{guid}']")
    if obj is None:
        return {"error": "Object XML element not found in file"}

    old_name = _get_prop(obj, "name")
    _set_prop(obj, "name", new_name)
    _write_xml(root, file_path)

    INDEX.objects[guid]["name"] = new_name
    _touch_fspro()
    return {"status": "ok", "guid": guid, "old_name": old_name, "new_name": new_name, "file": str(file_path)}


def _move_event(event_guid: str, folder_guid: str) -> dict:
    INDEX.ensure()
    event = INDEX.get(event_guid)
    if not event or event["class"] != "Event":
        return {"error": f"Event not found: {event_guid}"}
    folder = INDEX.get(folder_guid)
    if not folder or folder["class"] not in ("EventFolder", "MasterEventFolder"):
        return {"error": f"Folder not found or not an EventFolder: {folder_guid}"}

    file_path = Path(event["file"])
    root = _parse_xml(file_path)
    obj = root.find(f"object[@id='{event_guid}']")
    if obj is None:
        return {"error": "Event XML element not found"}

    _set_rel(obj, "folder", folder_guid)
    _write_xml(root, file_path)

    old_folder = event.get("folder")
    INDEX.objects[event_guid]["folder"] = folder_guid
    _touch_fspro()
    return {
        "status": "ok",
        "event_guid": event_guid,
        "old_folder": old_folder,
        "new_folder": folder_guid,
        "new_path": INDEX.resolve_path(folder_guid) + "/" + (event["name"] or event_guid),
    }


# ---------------------------------------------------------------------------
# Folder tools
# ---------------------------------------------------------------------------

def _list_folders() -> list[dict]:
    INDEX.ensure()
    results = []
    for guid, entry in INDEX.objects.items():
        if entry["class"] not in ("EventFolder", "MasterEventFolder"):
            continue
        path = INDEX.resolve_path(guid)
        results.append({"guid": guid, "name": entry["name"], "path": path, "class": entry["class"]})
    results.sort(key=lambda x: x["path"])
    return results


def _create_folder(name: str, parent_guid: str) -> dict:
    INDEX.ensure()
    parent = INDEX.get(parent_guid)
    if not parent or parent["class"] not in ("EventFolder", "MasterEventFolder"):
        return {"error": f"Parent folder not found: {parent_guid}"}

    new_guid = _new_guid()
    folder_dir = METADATA_ROOT / "EventFolder"
    folder_dir.mkdir(exist_ok=True)
    file_path = folder_dir / f"{new_guid}.xml"

    root = _make_objects_root()
    obj = ET.SubElement(root, "object")
    obj.set("class", "EventFolder")
    obj.set("id", new_guid)
    _set_prop(obj, "name", name)
    _set_rel(obj, "folder", parent_guid)
    _write_xml(root, file_path)

    INDEX.objects[new_guid] = {
        "class": "EventFolder",
        "name": name,
        "folder": parent_guid,
        "output": None,
        "mixer": None,
        "file": str(file_path),
    }
    _touch_fspro()
    return {
        "status": "ok",
        "guid": new_guid,
        "name": name,
        "parent_guid": parent_guid,
        "path": INDEX.resolve_path(new_guid),
        "file": str(file_path),
    }


def _delete_folder(folder_guid: str) -> dict:
    INDEX.ensure()
    folder = INDEX.get(folder_guid)
    if not folder or folder["class"] not in ("EventFolder",):
        return {"error": f"EventFolder not found: {folder_guid}"}

    children = [
        g for g, v in INDEX.objects.items()
        if v.get("folder") == folder_guid
    ]
    if children:
        return {
            "error": "Folder is not empty",
            "children": children[:20],
        }

    file_path = Path(folder["file"])
    file_path.unlink(missing_ok=True)
    del INDEX.objects[folder_guid]
    _touch_fspro()
    return {"status": "ok", "deleted_guid": folder_guid, "file": str(file_path)}


# ---------------------------------------------------------------------------
# Bank tools
# ---------------------------------------------------------------------------

def _list_banks() -> list[dict]:
    INDEX.ensure()
    results = []
    for guid, entry in INDEX.objects.items():
        if entry["class"] != "Bank":
            continue
        results.append({"guid": guid, "name": entry["name"], "file": entry["file"]})
    results.sort(key=lambda x: x["name"] or "")
    return results


def _add_bank(name: str) -> dict:
    INDEX.ensure()
    bank_folder_guid = next(
        (g for g, v in INDEX.objects.items() if v["class"] == "BankFolder"),
        None,
    )
    if bank_folder_guid is None:
        return {"error": "Could not find master BankFolder in project"}

    new_guid = _new_guid()
    bank_dir = METADATA_ROOT / "Bank"
    bank_dir.mkdir(exist_ok=True)
    file_path = bank_dir / f"{new_guid}.xml"

    root = _make_objects_root()
    obj = ET.SubElement(root, "object")
    obj.set("class", "Bank")
    obj.set("id", new_guid)
    _set_prop(obj, "name", name)
    _set_rel(obj, "folder", bank_folder_guid)
    _write_xml(root, file_path)

    INDEX.objects[new_guid] = {
        "class": "Bank",
        "name": name,
        "folder": bank_folder_guid,
        "output": None,
        "mixer": None,
        "file": str(file_path),
    }
    _touch_fspro()
    return {"status": "ok", "guid": new_guid, "name": name, "file": str(file_path)}


def _delete_object_file(guid: str) -> dict:
    INDEX.ensure()
    entry = INDEX.get(guid)
    if not entry:
        return {"error": f"Object not found: {guid}"}
    file_path = Path(entry["file"])
    file_path.unlink(missing_ok=True)
    del INDEX.objects[guid]
    _touch_fspro()
    return {"status": "ok", "deleted_guid": guid, "file": str(file_path)}


# ---------------------------------------------------------------------------
# Bus / Snapshot / Parameter tools
# ---------------------------------------------------------------------------

def _list_buses() -> list[dict]:
    INDEX.ensure()
    bus_classes = {"MixerGroup", "MixerReturn", "MixerMaster", "VCA"}
    results = []
    for guid, entry in INDEX.objects.items():
        if entry["class"] in bus_classes:
            path = INDEX.resolve_bus_path(guid)
            results.append({
                "guid": guid,
                "name": entry["name"],
                "class": entry["class"],
                "path": path,
                "file": entry["file"],
            })
    results.sort(key=lambda x: x["path"])
    return results


def _list_snapshots() -> list[dict]:
    INDEX.ensure()
    results = []
    for guid, entry in INDEX.objects.items():
        if entry["class"] == "Snapshot":
            results.append({"guid": guid, "name": entry["name"], "file": entry["file"]})
    results.sort(key=lambda x: x["name"] or "")
    return results


def _list_parameters() -> list[dict]:
    INDEX.ensure()
    results = []
    for guid, entry in INDEX.objects.items():
        if entry["class"] == "ParameterPreset":
            results.append({"guid": guid, "name": entry["name"], "file": entry["file"]})
    results.sort(key=lambda x: x["name"] or "")
    return results


# ---------------------------------------------------------------------------
# GUIDs rebuild
# ---------------------------------------------------------------------------

def _rebuild_guids() -> dict:
    INDEX.build()
    lines: list[str] = []

    def event_path(guid: str) -> str | None:
        entry = INDEX.objects.get(guid)
        if not entry or entry["class"] != "Event":
            return None
        folder = entry.get("folder") or ""
        parts: list[str] = []
        current = folder
        seen: set[str] = set()
        while current and current not in seen:
            seen.add(current)
            e = INDEX.objects.get(current)
            if e is None:
                break
            if e["class"] in ("MasterEventFolder",):
                break
            if e.get("name"):
                parts.append(e["name"])
            current = e.get("folder") or ""
        parts.reverse()
        parts.append(entry["name"] or guid)
        return "event:/" + "/".join(parts)

    for guid, entry in sorted(INDEX.objects.items()):
        cls = entry["class"]
        path: str | None = None
        if cls == "Event":
            path = event_path(guid)
        elif cls == "Bank":
            path = "bank:/" + (entry["name"] or guid)
        elif cls in ("MixerMaster", "MixerGroup", "MixerReturn", "VCA"):
            path = INDEX.resolve_bus_path(guid)
        elif cls == "Snapshot":
            path = INDEX.resolve_snapshot_path(guid)
        elif cls == "ParameterPreset":
            path = "parameter:/" + (entry["name"] or guid)
        if path:
            lines.append(f"{guid} {path}")

    lines.sort(key=lambda l: l.split(" ", 1)[1] if " " in l else l)

    with open(GUIDS_FILE, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")

    return {"status": "ok", "lines_written": len(lines), "file": str(GUIDS_FILE)}


# ---------------------------------------------------------------------------
# Project stats
# ---------------------------------------------------------------------------

def _project_stats() -> dict:
    INDEX.ensure()
    counts = Counter(v["class"] for v in INDEX.objects.values())
    return {
        "total_objects": len(INDEX.objects),
        "by_class": dict(counts.most_common()),
    }


# ---------------------------------------------------------------------------
# Git tools
# ---------------------------------------------------------------------------

def _git_status() -> dict:
    if not _git_available():
        return {"error": "Git repository not found. Run 'git init' in the project root first."}
    result = _git("status", "--short", check=False)
    lines = [l for l in result.stdout.splitlines() if "Metadata" in l or "GUIDs" in l]
    return {"changed_files": lines, "raw": result.stdout}


def _git_diff(path: str) -> dict:
    if not _git_available():
        return {"error": "Git repository not found."}
    target = path if path else "Metadata"
    result = _git("diff", "HEAD", "--", target, check=False)
    if not result.stdout:
        result = _git("diff", "--", target, check=False)
    return {"diff": result.stdout or "(no changes)"}


def _git_commit(message: str) -> dict:
    if not _git_available():
        return {"error": "Git repository not found."}
    _git("add", "Metadata", "GUIDs.txt", check=False)
    result = _git("commit", "-m", message, check=False)
    if result.returncode != 0:
        return {"error": result.stderr or result.stdout}
    return {"status": "ok", "output": result.stdout}


def _git_log(limit: int) -> dict:
    if not _git_available():
        return {"error": "Git repository not found."}
    result = _git(
        "log", f"-{limit}", "--oneline", "--format=%H %ai %s",
        "--", "Metadata", "GUIDs.txt",
        check=False,
    )
    return {"log": result.stdout}


# ---------------------------------------------------------------------------
# Snapshot (local backup) tools
# ---------------------------------------------------------------------------

SNAPSHOTS_DIR = PROJECT_ROOT / ".snapshots"


def _snapshot_create(label: str) -> dict:
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    folder_name = f"{ts}_{label}" if label else ts
    dest = SNAPSHOTS_DIR / folder_name
    shutil.copytree(METADATA_ROOT, dest / "Metadata")
    if GUIDS_FILE.exists():
        shutil.copy2(GUIDS_FILE, dest / "GUIDs.txt")
    meta = {
        "created": datetime.now().isoformat(),
        "label": label,
        "events": sum(1 for v in INDEX.objects.values() if v["class"] == "Event"),
        "banks": sum(1 for v in INDEX.objects.values() if v["class"] == "Bank"),
    }
    (dest / "snapshot_meta.json").write_text(json.dumps(meta, indent=2))
    return {"status": "ok", "snapshot": folder_name, "path": str(dest)}


def _snapshot_list() -> list[dict]:
    if not SNAPSHOTS_DIR.exists():
        return []
    results = []
    for entry in sorted(SNAPSHOTS_DIR.iterdir()):
        if not entry.is_dir():
            continue
        meta_file = entry / "snapshot_meta.json"
        meta = json.loads(meta_file.read_text()) if meta_file.exists() else {}
        results.append({"name": entry.name, "path": str(entry), **meta})
    return results


def _snapshot_restore(snapshot_name: str) -> dict:
    src = SNAPSHOTS_DIR / snapshot_name
    if not src.exists():
        return {"error": f"Snapshot not found: {snapshot_name}"}

    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_name = f"pre_restore_{ts}"
    backup_dest = SNAPSHOTS_DIR / backup_name
    shutil.copytree(METADATA_ROOT, backup_dest / "Metadata")

    shutil.rmtree(METADATA_ROOT)
    shutil.copytree(src / "Metadata", METADATA_ROOT)
    guids_src = src / "GUIDs.txt"
    if guids_src.exists():
        shutil.copy2(guids_src, GUIDS_FILE)

    INDEX.build()
    return {
        "status": "ok",
        "restored_from": snapshot_name,
        "backup_created": backup_name,
        "objects_indexed": len(INDEX.objects),
    }


# ---------------------------------------------------------------------------
# Repair / rebuild structure tools
# ---------------------------------------------------------------------------

def _repair_structure(auto_fix: bool = False) -> dict:
    issues: list[dict] = []
    parse_errors: list[str] = []
    guid_to_files: dict[str, list[str]] = {}

    all_raw: dict[str, dict] = {}
    for xml_file in sorted(METADATA_ROOT.rglob("*.xml")):
        try:
            root = _parse_xml(xml_file)
        except ET.ParseError as exc:
            parse_errors.append(f"{xml_file.relative_to(PROJECT_ROOT)}: {exc}")
            continue
        for obj in root.findall("object"):
            guid = obj.get("id")
            if not guid:
                continue
            cls = obj.get("class", "")
            name = _get_prop(obj, "name")
            folder = _get_rel(obj, "folder")
            output = _get_rel(obj, "output")
            rel_path = str(xml_file.relative_to(PROJECT_ROOT))
            if guid in guid_to_files:
                guid_to_files[guid].append(rel_path)
            else:
                guid_to_files[guid] = [rel_path]
            all_raw[guid] = {
                "class": cls, "name": name, "folder": folder,
                "output": output, "file": str(xml_file),
            }

    duplicates = {g: fs for g, fs in guid_to_files.items() if len(fs) > 1}

    master_event_folder_guid: str | None = None
    workspace_xml = METADATA_ROOT / "Workspace.xml"
    if workspace_xml.exists():
        try:
            ws_root = _parse_xml(workspace_xml)
            ws_obj = ws_root.find("object[@class='Workspace']")
            if ws_obj is not None:
                master_event_folder_guid = _get_rel(ws_obj, "masterEventFolder")
        except ET.ParseError:
            pass

    orphaned_events: list[str] = []
    fixes_applied: list[str] = []

    for guid, entry in all_raw.items():
        cls = entry["class"]
        if cls == "Event":
            folder = entry.get("folder")
            if folder and folder not in all_raw:
                issues.append({
                    "type": "orphaned_event_folder",
                    "guid": guid,
                    "name": entry.get("name"),
                    "missing_folder_guid": folder,
                    "file": str(Path(entry["file"]).relative_to(PROJECT_ROOT)),
                })
                orphaned_events.append(guid)
        elif cls == "EventFolder":
            folder = entry.get("folder")
            if folder and folder not in all_raw:
                issues.append({
                    "type": "orphaned_event_subfolder",
                    "guid": guid,
                    "name": entry.get("name"),
                    "missing_folder_guid": folder,
                    "file": str(Path(entry["file"]).relative_to(PROJECT_ROOT)),
                })
        elif cls in ("MixerGroup", "MixerReturn"):
            output = entry.get("output")
            if output and output not in all_raw:
                issues.append({
                    "type": "orphaned_bus_output",
                    "guid": guid,
                    "name": entry.get("name"),
                    "missing_output_guid": output,
                    "file": str(Path(entry["file"]).relative_to(PROJECT_ROOT)),
                })

    for e in parse_errors:
        issues.append({"type": "parse_error", "detail": e})
    for g, files in duplicates.items():
        issues.append({"type": "duplicate_guid", "guid": g, "files": files})

    if auto_fix and orphaned_events and master_event_folder_guid:
        for guid in orphaned_events:
            entry = all_raw[guid]
            file_path = Path(entry["file"])
            try:
                root = _parse_xml(file_path)
                obj = root.find(f"object[@id='{guid}']")
                if obj is not None:
                    _set_rel(obj, "folder", master_event_folder_guid)
                    _write_xml(root, file_path)
                    fixes_applied.append(guid)
            except Exception as exc:
                issues.append({"type": "fix_error", "guid": guid, "error": str(exc)})
        if fixes_applied:
            INDEX.build()
            _touch_fspro()

    return {
        "status": "ok",
        "total_issues": len(issues),
        "parse_errors": len(parse_errors),
        "duplicate_guids": len(duplicates),
        "orphaned_objects": len(orphaned_events),
        "fixes_applied": fixes_applied if auto_fix else "dry_run",
        "master_event_folder": master_event_folder_guid,
        "issues": issues,
    }


def _rebuild_structure() -> dict:
    guids_result = _rebuild_guids()
    _touch_fspro()
    INDEX.build()
    repair = _repair_structure(auto_fix=False)
    return {
        "status": "ok",
        "guids_rebuilt": guids_result,
        "objects_indexed": len(INDEX.objects),
        "issues_found": repair["total_issues"],
        "live_reload_triggered": FSPRO_FILE.exists(),
        "fspro": str(FSPRO_FILE),
    }


# ---------------------------------------------------------------------------
# Build output / project info tools
# ---------------------------------------------------------------------------

def _set_build_output(output_path: str) -> dict:
    workspace_xml = METADATA_ROOT / "Workspace.xml"
    if not workspace_xml.exists():
        return {"error": f"Workspace.xml not found: {workspace_xml}"}
    try:
        root = _parse_xml(workspace_xml)
    except ET.ParseError as exc:
        return {"error": f"Failed to parse Workspace.xml: {exc}"}

    ws_obj = root.find("object[@class='Workspace']")
    if ws_obj is None:
        return {"error": "No Workspace object found in Workspace.xml"}

    normalized = output_path.replace("\\", "/")
    _set_prop(ws_obj, "builtBanksOutputDirectory", normalized)
    _write_xml(root, workspace_xml)
    _touch_fspro()

    return {
        "status": "ok",
        "builtBanksOutputDirectory": normalized,
        "workspace_xml": str(workspace_xml),
    }


def _project_info() -> dict:
    build_output: str | None = None
    workspace_xml = METADATA_ROOT / "Workspace.xml"
    if workspace_xml.exists():
        try:
            root = _parse_xml(workspace_xml)
            ws_obj = root.find("object[@class='Workspace']")
            if ws_obj is not None:
                build_output = _get_prop(ws_obj, "builtBanksOutputDirectory")
        except ET.ParseError:
            pass

    INDEX.ensure()
    event_count = sum(1 for v in INDEX.objects.values() if v["class"] == "Event")
    bank_count = sum(1 for v in INDEX.objects.values() if v["class"] == "Bank")
    snapshot_count = sum(1 for v in INDEX.objects.values() if v["class"] == "Snapshot")
    bus_count = sum(1 for v in INDEX.objects.values() if v["class"] in ("MixerGroup", "MixerReturn", "MixerMaster", "VCA"))

    return {
        "project_root": str(PROJECT_ROOT),
        "fspro_file": str(FSPRO_FILE),
        "fspro_exists": FSPRO_FILE.exists(),
        "metadata_root": str(METADATA_ROOT),
        "guids_file": str(GUIDS_FILE),
        "guids_exists": GUIDS_FILE.exists(),
        "serialization_model": SERIALIZATION_MODEL,
        "built_banks_output_directory": build_output or "(not set)",
        "index_built": INDEX._built,
        "counts": {
            "events": event_count,
            "banks": bank_count,
            "buses_and_vcas": bus_count,
            "snapshots": snapshot_count,
            "total_indexed": len(INDEX.objects),
        },
    }


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

async def main():
    async with stdio_server() as (read_stream, write_stream):
        await app.run(read_stream, write_stream, app.create_initialization_options())


if __name__ == "__main__":
    import asyncio
    asyncio.run(main())
