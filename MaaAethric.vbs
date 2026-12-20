' MaaAethric v1.5.10-fix1 desktop launcher.
' Starts gui\server.py with pythonw.exe so double-clicking shows no console window.
' The server binds a random loopback port and opens its own Edge app window.
Option Explicit

Dim fso, sh, baseDir, script, exe, cmd

Set fso = CreateObject("Scripting.FileSystemObject")
Set sh = CreateObject("WScript.Shell")

baseDir = fso.GetParentFolderName(WScript.ScriptFullName)
sh.CurrentDirectory = baseDir
script = baseDir & "\gui\server.py"

If Not fso.FileExists(script) Then
    MsgBox "gui\server.py is missing. Please extract the whole folder again.", 16, "MaaAethric"
    WScript.Quit 1
End If

exe = baseDir & "\runtime\pythonw.exe"
If Not fso.FileExists(exe) Then exe = baseDir & "\.venv\Scripts\pythonw.exe"
If Not fso.FileExists(exe) Then exe = baseDir & "\custom\.venv\Scripts\pythonw.exe"
If Not fso.FileExists(exe) Then exe = "pythonw.exe"

cmd = """" & exe & """ """ & script & """"
sh.Run cmd, 0, False
