Set fso = CreateObject("Scripting.FileSystemObject")
dirPath = fso.GetParentFolderName(WScript.ScriptFullName)
pythonw = dirPath & "\.venv\Scripts\pythonw.exe"
mainPy = dirPath & "\main.py"
Set shell = CreateObject("WScript.Shell")
shell.CurrentDirectory = dirPath
shell.Run """" & pythonw & """ """ & mainPy & """", 0, False
