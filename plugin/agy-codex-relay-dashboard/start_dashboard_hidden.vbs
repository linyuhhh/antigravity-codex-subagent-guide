' Invisible launcher for Codex Relay Dashboard standalone Web UI (127.0.0.1:18799)
Option Explicit
Dim fso, shell, baseDir, serverPath, nodeExe, cmd
Set fso = CreateObject("Scripting.FileSystemObject")
Set shell = CreateObject("WScript.Shell")

baseDir = fso.GetParentFolderName(WScript.ScriptFullName)
serverPath = fso.BuildPath(baseDir, "sidecars\relay_dashboard\server.mjs")
If Not fso.FileExists(serverPath) Then WScript.Quit 1

nodeExe = "C:\Program Files\nodejs\node.exe"
If Not fso.FileExists(nodeExe) Then nodeExe = "node.exe"

cmd = """" & nodeExe & """ --max-old-space-size=384 """ & serverPath & """ --port 18799"
shell.Run cmd, 0, False
