"use strict";

const vscode = require("vscode");
const { execFile } = require("child_process");
const fs = require("fs");
const path = require("path");

/** @typedef {{
 *   indexed?: boolean,
 *   files?: number,
 *   symbols?: number,
 *   edges?: number,
 *   pins?: number,
 *   db_bytes?: number,
 *   coverage_pct?: number,
 *   cap_hit?: boolean,
 *   skipped_non_ignored?: number,
 *   skipped_detail?: string,
 *   last_indexed_at?: number,
 *   elapsed_ms?: number,
 *   files_reparsed?: number,
 *   files_removed?: number,
 *   root?: string,
 *   db_path?: string,
 *   pins_list?: Array<{id:number, target_path:string, target_symbol:string, kind:string, note:string}>
 * }} GraphStatus
 */

function formatCount(n) {
  const num = Number(n || 0);
  if (num >= 1000000) return `${(num / 1000000).toFixed(1)}M`;
  if (num >= 1000) return `${(num / 1000).toFixed(1)}k`;
  return String(num);
}

function formatBytes(b) {
  const num = Number(b || 0);
  if (num <= 0) return "0 B";
  if (num >= 1024 * 1024) return `${(num / (1024 * 1024)).toFixed(2)} MB`;
  if (num >= 1024) return `${(num / 1024).toFixed(1)} KB`;
  return `${num} B`;
}

function formatTimestamp(ts) {
  if (!ts || Number(ts) <= 0) return "never";
  try {
    return new Date(Number(ts) * 1000).toLocaleString();
  } catch {
    return String(ts);
  }
}

function getWorkspaceRoot() {
  const editor = vscode.window.activeTextEditor;
  if (editor && editor.document && editor.document.uri) {
    const wf = vscode.workspace.getWorkspaceFolder(editor.document.uri);
    if (wf) return wf.uri.fsPath;
  }
  const folders = vscode.workspace.workspaceFolders;
  if (folders && folders.length > 0) {
    return folders[0].uri.fsPath;
  }
  return "";
}

function safeJsonParse(raw, contextLabel) {
  try {
    return JSON.parse(raw);
  } catch (err) {
    const preview = String(raw || "").trim().slice(0, 160);
    throw new Error(`Invalid JSON from frostbyte ${contextLabel}: ${preview || "(empty)"}`);
  }
}

function resolvePythonCandidates(cwd) {
  const cfg = vscode.workspace.getConfiguration("frostbyteCodeGraph");
  const custom = (cfg.get("pythonPath") || "").trim();
  const list = [];
  if (custom) list.push(custom);
  if (cwd) {
    const venvPy = process.platform === "win32"
      ? path.join(cwd, ".venv", "Scripts", "python.exe")
      : path.join(cwd, ".venv", "bin", "python");
    if (fs.existsSync(venvPy)) list.push(venvPy);
  }
  if (process.platform === "win32") {
    const localApp = process.env.LOCALAPPDATA || "";
    const candidates = [
      path.join(localApp, "Programs", "Python", "Python313", "python.exe"),
      path.join(localApp, "Programs", "Python", "Python312", "python.exe"),
      path.join(localApp, "Programs", "Python", "Python311", "python.exe"),
    ];
    for (const c of candidates) {
      if (c && fs.existsSync(c)) list.push(c);
    }
    list.push("python");
  } else {
    list.push("python3", "python");
  }
  return [...new Set(list)];
}

function runFrostByteCli(args, cwd, outputChannel) {
  const candidates = resolvePythonCandidates(cwd);
  return new Promise((resolve, reject) => {
    let idx = 0;
    const tryNext = () => {
      if (idx >= candidates.length) {
        reject(new Error("Python with FrostByte not found. Set `frostbyteCodeGraph.pythonPath` in Settings."));
        return;
      }
      const py = candidates[idx++];
      const fullArgs = ["-m", "frostbyte.cli", ...args];
      execFile(
        py,
        fullArgs,
        {
          cwd: cwd || undefined,
          timeout: 120000,
          maxBuffer: 4 * 1024 * 1024,
          windowsHide: true,
        },
        (err, stdout, stderr) => {
          const errText = String(stderr || "");
          if (
            err &&
            (err.code === "ENOENT" ||
              /No module named ['"]?frostbyte/.test(errText))
          ) {
            tryNext();
            return;
          }
          if (outputChannel && errText.trim()) {
            outputChannel.appendLine(`[stderr] ${errText.trim()}`);
          }
          if (err) {
            const timeoutHint = err.killed ? " (timed out after 120s)" : "";
            reject(new Error(((errText || err.message || "frostbyte CLI failed").trim()) + timeoutHint));
            return;
          }
          resolve(String(stdout || ""));
        }
      );
    };
    tryNext();
  });
}

class StatusTreeItem extends vscode.TreeItem {
  constructor(label, description, iconId, command) {
    super(label, vscode.TreeItemCollapsibleState.None);
    this.description = description || "";
    if (iconId) {
      this.iconPath = new vscode.ThemeIcon(iconId);
    }
    if (command) {
      this.command = command;
    }
  }
}

class StatusProvider {
  constructor() {
    this._onDidChangeTreeData = new vscode.EventEmitter();
    this.onDidChangeTreeData = this._onDidChangeTreeData.event;
    /** @type {GraphStatus | null} */
    this.status = null;
    this.busy = false;
    this.busyText = "";
    this.error = "";
  }

  update({ status, busy, busyText, error }) {
    if (status !== undefined) this.status = status;
    if (busy !== undefined) this.busy = busy;
    if (busyText !== undefined) this.busyText = busyText;
    if (error !== undefined) this.error = error;
    this._onDidChangeTreeData.fire();
  }

  getTreeItem(element) {
    return element;
  }

  getChildren() {
    const items = [];
    if (this.busy) {
      items.push(new StatusTreeItem(this.busyText || "Indexing...", "running", "sync~spin"));
    }
    if (this.error) {
      items.push(
        new StatusTreeItem("Error", this.error.slice(0, 80), "error", {
          command: "frostbyteCodeGraph.showOutput",
          title: "Show Output",
        })
      );
    }
    const st = this.status;
    if (!st) {
      items.push(
        new StatusTreeItem("No workspace open or not loaded", "", "info", {
          command: "frostbyteCodeGraph.checkStatus",
          title: "Check Status",
        })
      );
      return items;
    }

    if (!st.indexed) {
      items.push(new StatusTreeItem("State", "UNINDEXED", "circle-outline"));
      items.push(
        new StatusTreeItem("Click to Index Workspace", "fast (~1-2s)", "play", {
          command: "frostbyteCodeGraph.refresh",
          title: "Refresh Graph",
        })
      );
      return items;
    }

    const cov = Number(st.coverage_pct ?? 100);
    const verified = !st.cap_hit && cov >= 99.5;
    items.push(
      new StatusTreeItem(
        "Coverage",
        verified ? `VERIFIED (${cov.toFixed(1)}%)` : `PARTIAL (${cov.toFixed(1)}%)`,
        verified ? "pass" : "warning"
      )
    );
    items.push(new StatusTreeItem("Files", `${st.files || 0} indexed`, "file-code"));
    items.push(new StatusTreeItem("Symbols", `${Number(st.symbols || 0).toLocaleString()}`, "symbol-class"));
    items.push(new StatusTreeItem("Edges", `${Number(st.edges || 0).toLocaleString()}`, "references"));
    items.push(new StatusTreeItem("DB Size", formatBytes(st.db_bytes), "database"));
    if (st.elapsed_ms !== undefined) {
      items.push(
        new StatusTreeItem(
          "Last Run",
          `${st.elapsed_ms} ms (+${st.files_reparsed || 0} / -${st.files_removed || 0})`,
          "watch"
        )
      );
    } else if (st.last_indexed_at) {
      items.push(new StatusTreeItem("Last Indexed", formatTimestamp(st.last_indexed_at), "history"));
    }
    items.push(
      new StatusTreeItem("Refresh Graph (Incremental)", "git-delta / mtime", "refresh", {
        command: "frostbyteCodeGraph.refresh",
        title: "Refresh Graph",
      })
    );
    items.push(
      new StatusTreeItem("Force Full Reindex", "rebuild from scratch", "sync", {
        command: "frostbyteCodeGraph.reindex",
        title: "Force Full Reindex",
      })
    );
    return items;
  }
}

class PinTreeItem extends vscode.TreeItem {
  constructor(pin) {
    const tgt = [pin.target_path || "*", pin.target_symbol || "*"].join(":");
    super(`#${pin.id} [${pin.kind}] ${tgt}`, vscode.TreeItemCollapsibleState.None);
    this.pin = pin;
    this.description = pin.note;
    this.tooltip = `#${pin.id} [${pin.kind}] ${tgt}\n${pin.note}`;
    this.contextValue = "codegraphPin";
    this.iconPath = new vscode.ThemeIcon(pin.kind === "pitfall" ? "warning" : "pin");
  }
}

class PinsProvider {
  constructor() {
    this._onDidChangeTreeData = new vscode.EventEmitter();
    this.onDidChangeTreeData = this._onDidChangeTreeData.event;
    this.pins = [];
  }

  setPins(pins) {
    this.pins = Array.isArray(pins) ? pins : [];
    this._onDidChangeTreeData.fire();
  }

  getTreeItem(element) {
    return element;
  }

  getChildren() {
    return this.pins.map((p) => new PinTreeItem(p));
  }
}

function activate(context) {
  const output = vscode.window.createOutputChannel("FrostByte CodeGraph");
  const statusProvider = new StatusProvider();
  const pinsProvider = new PinsProvider();

  const statusView = vscode.window.createTreeView("frostbyteCodeGraph.statusView", {
    treeDataProvider: statusProvider,
  });
  const pinsView = vscode.window.createTreeView("frostbyteCodeGraph.pinsView", {
    treeDataProvider: pinsProvider,
  });

  const statusBar = vscode.window.createStatusBarItem(vscode.StatusBarAlignment.Right, 95);
  statusBar.command = "frostbyteCodeGraph.openMenu";

  function renderStatusBar(st, busyText, errText) {
    const show = vscode.workspace.getConfiguration("frostbyteCodeGraph").get("showStatusBar", true);
    if (!show) {
      statusBar.hide();
      return;
    }
    if (busyText) {
      statusBar.text = `$(sync~spin) CodeGraph: ${busyText}`;
      statusBar.tooltip = "FrostByte CodeGraph is updating...";
      statusBar.show();
      return;
    }
    if (errText) {
      statusBar.text = "$(warning) CodeGraph: Error";
      statusBar.tooltip = `FrostByte CodeGraph error:\n${errText}\n\nClick for menu`;
      statusBar.show();
      return;
    }
    if (!st || !st.indexed) {
      statusBar.text = "$(database) CodeGraph: Unindexed";
      statusBar.tooltip = "FrostByte CodeGraph not indexed yet.\nClick to Refresh / Index.";
      statusBar.show();
      return;
    }
    const cov = Number(st.coverage_pct ?? 100);
    const badge = !st.cap_hit && cov >= 99.5 ? "VERIFIED" : `PARTIAL ${cov.toFixed(1)}%`;
    statusBar.text = `$(database) CodeGraph: ${st.files}f · ${formatCount(st.symbols)} sym · ${formatBytes(st.db_bytes)}`;
    statusBar.tooltip = [
      `FrostByte CodeGraph [${badge}]`,
      `Files: ${st.files} | Symbols: ${Number(st.symbols || 0).toLocaleString()} | Edges: ${Number(st.edges || 0).toLocaleString()}`,
      `Pins: ${st.pins || 0} | DB: ${formatBytes(st.db_bytes)}`,
      st.elapsed_ms !== undefined ? `Last refresh: ${st.elapsed_ms} ms` : "",
      "Click for Quick Menu (Refresh / Reindex / Pins)",
    ]
      .filter(Boolean)
      .join("\n");
    statusBar.show();
  }

  let inFlight = false;

  async function runGraphAction(action, { force = false, silent = false } = {}) {
    const root = getWorkspaceRoot();
    if (!root) {
      statusProvider.update({ status: null, busy: false, error: "" });
      pinsProvider.setPins([]);
      renderStatusBar(null, "", "");
      return null;
    }
    if (inFlight) {
      if (!silent) vscode.window.showInformationMessage("FrostByte CodeGraph is already running...");
      return null;
    }
    inFlight = true;
    const label = action === "index" ? (force ? "Reindexing..." : "Refreshing...") : "Checking...";
    statusProvider.update({ busy: true, busyText: label, error: "" });
    renderStatusBar(statusProvider.status, label, "");
    try {
      const cliArgs = ["graph", action, "--root", root, "--json"];
      if (force) cliArgs.push("--force");
      output.appendLine(`> frostbyte ${cliArgs.join(" ")}`);
      const raw = await runFrostByteCli(cliArgs, root, output);
      const data = safeJsonParse(raw, `graph ${action}`);
      statusProvider.update({ status: data, busy: false, busyText: "", error: "" });
      pinsProvider.setPins(data.pins_list || []);
      renderStatusBar(data, "", "");
      if (action === "index") {
        const msg = `FrostByte CodeGraph ${force ? "reindexed" : "refreshed"}: ${data.files} files, ${Number(data.symbols || 0).toLocaleString()} symbols (${data.elapsed_ms ?? "?"} ms, ${formatBytes(data.db_bytes)})`;
        output.appendLine(msg);
        if (!silent) vscode.window.showInformationMessage(msg);
      }
      return data;
    } catch (err) {
      const msg = err && err.message ? err.message : String(err);
      output.appendLine(`[error] ${msg}`);
      statusProvider.update({ busy: false, busyText: "", error: msg });
      renderStatusBar(statusProvider.status, "", msg);
      if (!silent) vscode.window.showErrorMessage(`FrostByte CodeGraph: ${msg}`);
      return null;
    } finally {
      inFlight = false;
    }
  }

  async function addPinFlow() {
    const root = getWorkspaceRoot();
    if (!root) return;
    const editor = vscode.window.activeTextEditor;
    const defaultPath = editor && editor.document.uri.scheme === "file"
      ? path.relative(root, editor.document.uri.fsPath).replace(/\\/g, "/")
      : "";
    const targetPath = await vscode.window.showInputBox({
      title: "FrostByte Pin (1/4): Target File Path",
      prompt: "Relative file path (leave empty for symbol-only pin)",
      value: defaultPath,
    });
    if (targetPath === undefined) return;

    const targetSymbol = await vscode.window.showInputBox({
      title: "FrostByte Pin (2/4): Target Symbol",
      prompt: "Class/function name or qualname (optional if path given)",
      placeHolder: "e.g. CodeGraph or PrefixRewriter",
    });
    if (targetSymbol === undefined) return;

    if (!targetPath.trim() && !targetSymbol.trim()) {
      vscode.window.showWarningMessage("FrostByte Pin: provide at least a target file path or target symbol.");
      return;
    }

    const kindPick = await vscode.window.showQuickPick(
      [
        { label: "invariant", description: "Hard rule that must never be violated" },
        { label: "pitfall", description: "Non-obvious trap / subtle bug warning" },
        { label: "decision", description: "Architectural decision rationale" },
      ],
      { title: "FrostByte Pin (3/4): Kind" }
    );
    if (!kindPick) return;

    const note = await vscode.window.showInputBox({
      title: "FrostByte Pin (4/4): Note",
      prompt: "Short 1-line invariant or warning (auto-injected into fb_read_slices/fb_pack)",
      validateInput: (v) => (v && v.trim() ? null : "Note is required"),
    });
    if (!note) return;

    try {
      const cliArgs = [
        "graph",
        "pin",
        "--root",
        root,
        "--pin-action",
        "add",
        "--pin-kind",
        kindPick.label,
        `--pin-note=${note.trim()}`,
        "--json",
      ];
      if (targetPath.trim()) cliArgs.push("--pin-path", targetPath.trim());
      if (targetSymbol.trim()) cliArgs.push("--pin-symbol", targetSymbol.trim());
      const raw = await runFrostByteCli(cliArgs, root, output);
      const res = safeJsonParse(raw, "graph pin add");
      output.appendLine(res.message || "Pin added");
      vscode.window.showInformationMessage(res.message || "Pin added");
      await runGraphAction("status", { silent: true });
    } catch (err) {
      vscode.window.showErrorMessage(`Add pin failed: ${err.message || err}`);
    }
  }

  async function deletePinFlow(item) {
    const root = getWorkspaceRoot();
    if (!root) return;
    let pinId = item && item.pin ? item.pin.id : null;
    if (!pinId) {
      const picks = pinsProvider.pins.map((p) => ({
        label: `#${p.id} [${p.kind}] ${p.target_path || "*"}:${p.target_symbol || "*"}`,
        description: p.note,
        pinId: p.id,
      }));
      if (picks.length === 0) {
        vscode.window.showInformationMessage("No pins to delete.");
        return;
      }
      const chosen = await vscode.window.showQuickPick(picks, { title: "Select Pin to Delete" });
      if (!chosen) return;
      pinId = chosen.pinId;
    }
    try {
      const raw = await runFrostByteCli(
        ["graph", "pin", "--root", root, "--pin-action", "delete", "--pin-id", String(pinId), "--json"],
        root,
        output
      );
      const res = safeJsonParse(raw, "graph pin delete");
      output.appendLine(res.message || `Removed pin #${pinId}`);
      vscode.window.showInformationMessage(res.message || `Removed pin #${pinId}`);
      await runGraphAction("status", { silent: true });
    } catch (err) {
      vscode.window.showErrorMessage(`Delete pin failed: ${err.message || err}`);
    }
  }

  async function packSymbolFlow() {
    const root = getWorkspaceRoot();
    if (!root) return;
    const query = await vscode.window.showInputBox({
      title: "FrostByte CodeGraph: Pack Symbol Context",
      prompt: "Enter symbol or keyword (shows definition, callers, related tests, and pins)",
      placeHolder: "e.g. PrefixRewriter",
    });
    if (!query || !query.trim()) return;
    try {
      const out = await runFrostByteCli(["graph", "pack", query.trim(), "--root", root], root, output);
      output.clear();
      output.appendLine(out);
      output.show(true);
    } catch (err) {
      vscode.window.showErrorMessage(`Pack symbol failed: ${err.message || err}`);
    }
  }

  async function runTextReportFlow(action, title) {
    const root = getWorkspaceRoot();
    if (!root) return;
    try {
      const out = await runFrostByteCli(["graph", action, "--root", root], root, output);
      output.clear();
      output.appendLine(`=== ${title} ===`);
      output.appendLine(out);
      output.show(true);
    } catch (err) {
      vscode.window.showErrorMessage(`${title} failed: ${err.message || err}`);
    }
  }

  async function pinSyncFlow(pinAction) {
    const root = getWorkspaceRoot();
    if (!root) return;
    try {
      const raw = await runFrostByteCli(
        ["graph", "pin", "--root", root, "--pin-action", pinAction, "--json"],
        root,
        output
      );
      const res = safeJsonParse(raw, `graph pin ${pinAction}`);
      output.appendLine(res.message || `Pins ${pinAction}ed`);
      vscode.window.showInformationMessage(res.message || `Pins ${pinAction}ed`);
      await runGraphAction("status", { silent: true });
    } catch (err) {
      vscode.window.showErrorMessage(`Pins ${pinAction} failed: ${err.message || err}`);
    }
  }

  async function openQuickMenu() {
    const st = statusProvider.status;
    const summary = st && st.indexed
      ? `${st.files} files · ${Number(st.symbols || 0).toLocaleString()} symbols · ${formatBytes(st.db_bytes)}`
      : "Unindexed";
    const pick = await vscode.window.showQuickPick(
      [
        { label: "$(refresh) Refresh Graph (Incremental)", description: "Fast git-delta / mtime update", id: "refresh" },
        { label: "$(sync) Force Full Reindex", description: "Rebuild entire SQLite graph from scratch", id: "reindex" },
        { label: "$(pulse) Check Status", description: summary, id: "status" },
        { label: "$(git-compare) Git Diff Impact", description: "Impacted callers & tests for current git diff", id: "diffImpact" },
        { label: "$(layers) Architecture Summary", description: "Module counts & top hub files", id: "arch" },
        { label: "$(pin) Add Architectural Pin", description: "Attach invariant/pitfall to file or symbol", id: "addPin" },
        { label: "$(export) Export Pins (.frostbyte/pins.json)", description: "Save pins to repo for team sharing", id: "exportPins" },
        { label: "$(cloud-download) Import Pins (.frostbyte/pins.json)", description: "Load shared team pins into local DB", id: "importPins" },
        { label: "$(search) Pack Symbol Context", description: "Inspect symbol, callers & related tests", id: "pack" },
        { label: "$(output) Show Output Log", description: "Open FrostByte CodeGraph log", id: "output" },
      ],
      { title: `FrostByte CodeGraph (${summary})` }
    );
    if (!pick) return;
    if (pick.id === "refresh") await runGraphAction("index", { force: false });
    else if (pick.id === "reindex") await runGraphAction("index", { force: true });
    else if (pick.id === "status") await runGraphAction("status", { silent: false });
    else if (pick.id === "diffImpact") await runTextReportFlow("diff-impact", "Git Diff Impact");
    else if (pick.id === "arch") await runTextReportFlow("arch", "Architecture Summary");
    else if (pick.id === "addPin") await addPinFlow();
    else if (pick.id === "exportPins") await pinSyncFlow("export");
    else if (pick.id === "importPins") await pinSyncFlow("import");
    else if (pick.id === "pack") await packSymbolFlow();
    else if (pick.id === "output") output.show(true);
  }

  let lastRoot = getWorkspaceRoot();

  context.subscriptions.push(
    output,
    statusBar,
    statusView,
    pinsView,
    statusView.onDidChangeVisibility((e) => {
      if (e.visible) runGraphAction("status", { silent: true });
    }),
    pinsView.onDidChangeVisibility((e) => {
      if (e.visible) runGraphAction("status", { silent: true });
    }),
    vscode.commands.registerCommand("frostbyteCodeGraph.openMenu", openQuickMenu),
    vscode.commands.registerCommand("frostbyteCodeGraph.checkStatus", () => runGraphAction("status", { silent: true })),
    vscode.commands.registerCommand("frostbyteCodeGraph.refresh", () => runGraphAction("index", { force: false })),
    vscode.commands.registerCommand("frostbyteCodeGraph.reindex", () => runGraphAction("index", { force: true })),
    vscode.commands.registerCommand("frostbyteCodeGraph.addPin", addPinFlow),
    vscode.commands.registerCommand("frostbyteCodeGraph.deletePin", deletePinFlow),
    vscode.commands.registerCommand("frostbyteCodeGraph.packSymbol", packSymbolFlow),
    vscode.commands.registerCommand("frostbyteCodeGraph.showOutput", () => output.show(true)),
    vscode.workspace.onDidChangeWorkspaceFolders(() => {
      lastRoot = getWorkspaceRoot();
      runGraphAction("status", { silent: true });
    }),
    vscode.window.onDidChangeActiveTextEditor(() => {
      const nextRoot = getWorkspaceRoot();
      if (nextRoot && nextRoot !== lastRoot) {
        lastRoot = nextRoot;
        runGraphAction("status", { silent: true });
      }
    })
  );

  // Initial lightweight status read on startup (no background polling, zero SSD storm)
  runGraphAction("status", { silent: true });
}

function deactivate() {}

module.exports = { activate, deactivate };
