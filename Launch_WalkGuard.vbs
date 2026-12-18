Set fso = CreateObject("Scripting.FileSystemObject")
Set WshShell = CreateObject("WScript.Shell")

scriptDir = fso.GetParentFolderName(WScript.ScriptFullName)
appPath = fso.BuildPath(scriptDir, "WalkGuard.pyw")

' Prefer pythonw.exe (no console window), fall back to python.exe
On Error Resume Next
WshShell.Run "pythonw.exe """ & appPath & """", 0, False
If Err.Number <> 0 Then
    Err.Clear
    WshShell.Run "python.exe """ & appPath & """", 0, False
End If
On Error GoTo 0
