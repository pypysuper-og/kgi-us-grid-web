Option Explicit
Dim shell, files, folder, command, argument, showProgress
Set shell = CreateObject("WScript.Shell")
Set files = CreateObject("Scripting.FileSystemObject")
folder = files.GetParentFolderName(WScript.ScriptFullName)
showProgress = True
command = "powershell.exe -NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File """ & folder & "\start.ps1"""
For Each argument In WScript.Arguments
    Select Case LCase(argument)
        Case "--port": argument = "-Port"
        Case "--runtime": argument = "-Runtime"
        Case "--no-browser": argument = "-NoBrowser"
        Case "--browser": argument = "-Browser"
    End Select
    If Left(LCase(argument), 2) = "-n" Then showProgress = False
    command = command & " """ & Replace(argument, """", """""") & """"
Next
If showProgress Then ShowPreview
shell.Run command, 0, False

Sub ShowPreview
    ' Optional first frame. Source-only packages and older hosts start as usual.
    On Error Resume Next
    Dim bin, receipt, features, env
    bin = folder & "\desktop\bin\"
    If Not files.FileExists(bin & "us-grid-desktop.exe") Then Exit Sub
    Set receipt = files.OpenTextFile(bin & "BUILD.json", 1)
    If Err.Number <> 0 Then Exit Sub
    features = Replace(receipt.ReadAll, " ", "")
    receipt.Close
    If InStr(features, """startup_preview"":true") = 0 Then Exit Sub
    Set env = shell.Environment("PROCESS")
    env("KGI_GRID_PREVIEW") = Replace(files.GetTempName & files.GetTempName, ".", "")
    shell.Run """" & bin & "us-grid-desktop.exe"" --startup-preview", 4, False
End Sub
