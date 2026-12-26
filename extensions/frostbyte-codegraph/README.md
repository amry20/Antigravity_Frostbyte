# FrostByte CodeGraph (Antigravity / VS Code Extension)

Lightweight, zero-daemon IDE extension for **FrostByte Codebase Memory**:
- **Status Bar**: Live count of indexed files, symbols, DB size, and coverage state.
- **Sidebar View**: One-click **Refresh Graph (Incremental)**, **Force Full Reindex**, **Pack Symbol Context**, and **Architectural Pins** manager.
- **Zero background watchers**: Never polls or thrashes SSD; runs only on startup status check or when you click a button.

## Build & Install (.vsix)

```powershell
python scripts/build_codegraph_vsix.py --install
```
