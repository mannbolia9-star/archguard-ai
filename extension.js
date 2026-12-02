// Minimal ArchGuard VS Code extension: shells out to `archguard check --format json`
// so IDE feedback is identical to what CI will enforce. Check pasted AI snippets before you push.
const vscode = require("vscode");
const cp = require("child_process");

function activate(context) {
  const diagnostics = vscode.languages.createDiagnosticCollection("archguard");
  const timers = new Map();
  context.subscriptions.push(diagnostics);

  const config = () => vscode.workspace.getConfiguration("archguard");

  function run(doc) {
    if (doc.uri.scheme !== "file") return;
    const folder = vscode.workspace.getWorkspaceFolder(doc.uri);
    if (!folder) return;
    const rel = vscode.workspace.asRelativePath(doc.uri, false);
    const args = ["--root", folder.uri.fsPath, "check", "--files", rel, "--review", "--format", "json", "--fail-on", "never"];
    cp.execFile(config().get("executable", "archguard"), args, { maxBuffer: 10 * 1024 * 1024 }, (err, stdout) => {
      let data;
      try { data = JSON.parse(stdout); } catch { return; } // CLI missing or config error: stay silent
      diagnostics.set(doc.uri, data.findings.filter(f => f.file === rel).map(f => {
        const line = Math.max(0, f.line - 1);
        const range = doc.lineAt(Math.min(line, doc.lineCount - 1)).range;
        const d = new vscode.Diagnostic(
          range,
          f.message + (f.suggestion ? `\n→ ${f.suggestion}` : "") + (f.ai_generated ? "\n(file looks AI-generated)" : ""),
          f.severity === "error" ? vscode.DiagnosticSeverity.Error : vscode.DiagnosticSeverity.Warning
        );
        d.source = "ArchGuard";
        d.code = f.rule;
        return d;
      }));
    });
  }

  context.subscriptions.push(
    vscode.workspace.onDidSaveTextDocument(run),
    vscode.workspace.onDidOpenTextDocument(run),
    vscode.workspace.onDidCloseTextDocument(d => diagnostics.delete(d.uri)),
    vscode.workspace.onDidChangeTextDocument(e => {
      if (!config().get("runOnType")) return;
      clearTimeout(timers.get(e.document.uri.toString()));
      timers.set(e.document.uri.toString(), setTimeout(() => run(e.document), 1200));
    }),
    vscode.commands.registerCommand("archguard.checkWorkspace", () =>
      vscode.workspace.textDocuments.forEach(run))
  );
  vscode.workspace.textDocuments.forEach(run);
}

module.exports = { activate, deactivate() {} };
