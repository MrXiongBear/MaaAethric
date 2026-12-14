Set fs = CreateObject("Scripting.FileSystemObject")
Set sh = CreateObject("WScript.Shell")
ps = fs.BuildPath(fs.GetParentFolderName(WScript.ScriptFullName), "scripts\rollback115.ps1")
sh.Run "powershell.exe -NoProfile -ExecutionPolicy Bypass -File """ & ps & """", 0, False
