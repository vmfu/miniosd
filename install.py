"""install.py - install MiniOSD for the current user without administrator rights:
copy miniosd.pyw to %LOCALAPPDATA%\\MiniOSD and register a logon task that runs it without
a console window (pythonw.exe), with no execution time limit and three restarts a minute
apart when the process dies.

  python install.py              install or update: replaces the copy, restarts the overlay
  python install.py --uninstall  remove the task and the copy (the config in %APPDATA% stays)
  python install.py --status     show the task and the running instance
"""
import os
import shutil
import subprocess
import sys
from pathlib import Path

NAME = "MiniOSD"
SRC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "miniosd.pyw")
DST_DIR = os.path.join(os.environ["LOCALAPPDATA"], NAME)
DST = os.path.join(DST_DIR, "miniosd.pyw")

STOP_RUNNING = (
    "Get-CimInstance Win32_Process | Where-Object { "
    "$_.Name -like 'python*' -and $_.CommandLine -like '*miniosd.pyw*' } | "
    "ForEach-Object { Stop-Process -Id $_.ProcessId -Force; 'stopped pid ' + $_.ProcessId }"
)
REGISTER = (
    "$exe = $env:MINIOSD_EXE; $args = $env:MINIOSD_ARGS\n"
    "$act = New-ScheduledTaskAction -Execute $exe -Argument $args\n"
    "$trg = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME\n"
    "$set = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries "
    "-ExecutionTimeLimit (New-TimeSpan -Seconds 0) -MultipleInstances IgnoreNew "
    "-RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1)\n"
    f"Register-ScheduledTask -TaskName '{NAME}' -Action $act -Trigger $trg -Settings $set -Force | Out-Null\n"
    f"Start-ScheduledTask -TaskName '{NAME}'\n"
    f"'task {NAME}: ' + (Get-ScheduledTask -TaskName '{NAME}').State + ' -> ' + $exe + ' ' + $args\n"
)
UNREGISTER = (
    f"Unregister-ScheduledTask -TaskName '{NAME}' -Confirm:$false -ErrorAction SilentlyContinue; 'task removed'"
)
STATUS = (
    f"$t = Get-ScheduledTask -TaskName '{NAME}' -ErrorAction SilentlyContinue\n"
    "if ($t) { 'task ' + $t.TaskName + ': ' + $t.State + ' -> ' + $t.Actions[0].Execute + ' ' + $t.Actions[0].Arguments; "
    f"  'last result ' + (Get-ScheduledTaskInfo -TaskName '{NAME}').LastTaskResult + ' (0 = ok)' }} "
    "else { 'task: none' }\n"
    "$p = @(Get-CimInstance Win32_Process | Where-Object { $_.Name -like 'python*' -and $_.CommandLine -like '*miniosd.pyw*' })\n"
    "'running instances: ' + $p.Count\n"
)


def gui_interpreter():
    """pythonw.exe of the running interpreter's installation: no console window, and its
    exit code reaches Task Scheduler (conhost.exe --headless swallows it, so the restart
    on failure would never fire)."""
    for cand in (Path(sys.executable).with_name("pythonw.exe"), Path(sys.base_prefix) / "pythonw.exe"):
        if cand.exists():
            return cand
    return None


def ps(script, **env):
    r = subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", script],
                       env=dict(os.environ, **env), capture_output=True, text=True, encoding="utf-8", errors="replace")
    out = (r.stdout or "").strip()
    if r.returncode != 0 or r.stderr.strip():
        out += ("\n" + r.stderr.strip()) if out else r.stderr.strip()
    return out


def main(argv):
    if "--status" in argv:
        print(ps(STATUS))
        return
    print(ps(STOP_RUNNING))
    if "--uninstall" in argv:
        print(ps(UNREGISTER))
        if os.path.isdir(DST_DIR):
            shutil.rmtree(DST_DIR, ignore_errors=True)
        print("copy removed:", DST, "exists:", os.path.exists(DST))
        return
    if not os.path.exists(SRC):
        sys.exit(f"miniosd.pyw not found next to install.py: {SRC}")
    os.makedirs(DST_DIR, exist_ok=True)
    shutil.copy2(SRC, DST)
    print("installed:", DST)
    pythonw = gui_interpreter()
    if pythonw:
        exe, args = str(pythonw), f'-X utf8 "{DST}"'
    else:                                             # fallback: python.exe inside a headless console
        exe, args = "conhost.exe", f'--headless "{sys.executable}" -X utf8 "{DST}"'
    print(ps(REGISTER, MINIOSD_EXE=exe, MINIOSD_ARGS=args))


if __name__ == "__main__":
    main(sys.argv[1:])
