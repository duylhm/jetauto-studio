"""Blocking desktop operations; callers must dispatch them to a thread."""
import os
import shutil
import subprocess


def pick_folder(initial_dir: str | None) -> str | None:
    # Only a constant script is executed. User input travels through an environment variable.
    script = """
Add-Type -AssemblyName System.Windows.Forms
$dialog = New-Object System.Windows.Forms.FolderBrowserDialog
try {
    if ($env:JETAUTO_PICKER_INITIAL) { $dialog.SelectedPath = $env:JETAUTO_PICKER_INITIAL }
    if ($dialog.ShowDialog() -eq [System.Windows.Forms.DialogResult]::OK) {
        [Console]::OutputEncoding = [System.Text.Encoding]::UTF8
        [Console]::Write($dialog.SelectedPath)
    }
} finally { $dialog.Dispose() }
"""
    env = os.environ.copy()
    env["JETAUTO_PICKER_INITIAL"] = initial_dir or ""
    result = subprocess.run(["powershell.exe", "-NoProfile", "-STA", "-NonInteractive", "-Command", script],
                            env=env, capture_output=True, encoding="utf-8", check=True)
    return result.stdout.strip() or None


def folder_free_mib(path: str | None) -> int | None:
    if path is None:
        return None
    try:
        return shutil.disk_usage(path).free // (1024 * 1024)
    except OSError:
        return None
