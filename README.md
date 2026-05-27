# fmod-mcp

An MCP (Model Context Protocol) server for **FMOD Studio** projects.  
Lets AI assistants (Claude, Windsurf, Cursor, etc.) read, modify, repair, and
version-control an FMOD Studio project by directly manipulating the XML
Metadata files — no FMOD Studio scripting API required.

---

## Features

| Category | Tools |
|---|---|
| **Events** | `fmod_list_events`, `fmod_get_event`, `fmod_rename_event`, `fmod_move_event` |
| **Folders** | `fmod_list_folders`, `fmod_create_folder`, `fmod_delete_folder` |
| **Banks** | `fmod_list_banks`, `fmod_add_bank`, `fmod_rename_bank`, `fmod_delete_bank` |
| **Mixer** | `fmod_list_buses` (with resolved `bus:/` paths), `fmod_list_snapshots`, `fmod_list_parameters` |
| **GUIDs** | `fmod_rebuild_guids` — regenerates `GUIDs.txt` with correct `event:/bank:/bus:/vca:/snapshot:/parameter:` paths |
| **Live reload** | `fmod_live_reload` — touches `.fspro` so FMOD Studio reloads from disk |
| **Repair** | `fmod_repair_structure` — detects orphaned objects, duplicate GUIDs, parse errors; optional `auto_fix` |
| **Rebuild** | `fmod_rebuild_structure` — full re-scan + GUIDs.txt regeneration + live reload |
| **Build output** | `fmod_set_build_output` — sets `builtBanksOutputDirectory` in `Workspace.xml` |
| **Project info** | `fmod_project_info` — all key paths and object counts |
| **Git** | `fmod_git_status`, `fmod_git_diff`, `fmod_git_commit`, `fmod_git_log` |
| **Snapshots** | `fmod_snapshot_create`, `fmod_snapshot_list`, `fmod_snapshot_restore` |
| **Index** | `fmod_reload_index`, `fmod_project_stats` |

Every write operation automatically touches the `.fspro` file to trigger a
live reload in FMOD Studio.

---

## Installation

### Option A: Install from PyPI (recommended)

```bash
pip install fmod-mcp
```

Or with a virtual environment (recommended):

```bash
python -m venv .venv
.venv/Scripts/activate      # Windows
source .venv/bin/activate   # macOS / Linux
pip install fmod-mcp
```

### Option B: Copy into your project

Place `server.py` inside a folder called `fmod_mcp/` in your FMOD Studio
project root (next to the `.fspro` file):

```
MyProject/
├── MyProject.fspro
├── Metadata/
├── GUIDs.txt
└── fmod_mcp/
    └── server.py
```

Then install the `mcp` package:

```bash
pip install mcp
```

### 3. Configure your MCP client

**Windsurf / Cursor** — add to `.windsurf/mcp.json` or equivalent:

```json
{
  "mcpServers": {
    "fmod": {
      "command": ".venv/Scripts/python.exe",
      "args": ["-m", "fmod_mcp"],
      "cwd": "/absolute/path/to/your/FmodProject"
    }
  }
}
```

**Claude Desktop** — add to `claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "fmod": {
      "command": "python",
      "args": ["-m", "fmod_mcp"],
      "cwd": "/absolute/path/to/your/FmodProject"
    }
  }
}
```

---

## Live Reload

`fmod_live_reload` updates the `.fspro` file's modification timestamp.
FMOD Studio watches this file and will prompt you to reload when it changes.

Every rename, move, create, and delete operation calls this automatically.

---

## Repair & Rebuild

```
fmod_repair_structure          # dry-run: report all issues
fmod_repair_structure auto_fix=true   # fix orphaned events
fmod_rebuild_structure         # full rebuild + GUIDs.txt + live reload
```

---

## Requirements

- Python 3.10+
- `mcp >= 1.0.0`
- FMOD Studio project with standard `Metadata/` layout

---

## License

MIT
