@echo off
rem DicomHub launcher for Windows (Command Prompt / double-click).
rem The real logic lives in start.ps1; this only invokes PowerShell with
rem the execution policy bypassed for this file.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0start.ps1" %*
