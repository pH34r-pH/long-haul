"""The per-user scheduled task that runs the gateway at logon while the provider is on.

`schtasks.exe` creates, enables, disables and deletes a task that runs as the current user with
least privilege, so neither install nor the on/off switch needs an elevated shell.
"""
from __future__ import annotations

import os
import subprocess
import tempfile
from pathlib import Path
from typing import Protocol
from xml.etree import ElementTree
from xml.sax.saxutils import escape

TASK_NAME = "Long Haul provider"
_NS = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}
_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class TaskScheduler(Protocol):
    def create(self, name: str, xml: str) -> None: ...
    def enable(self, name: str) -> None: ...
    def disable(self, name: str) -> None: ...
    def run(self, name: str) -> None: ...
    def end(self, name: str) -> None: ...
    def delete(self, name: str) -> None: ...
    def export(self, name: str) -> str | None: ...


def current_user() -> str:
    import getpass

    domain, user = os.environ.get("USERDOMAIN"), os.environ.get("USERNAME") or getpass.getuser()
    return f"{domain}\\{user}" if domain else user


def task_xml(*, user: str, command: Path, arguments: str, working_directory: Path, enabled: bool) -> str:
    return f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Description>Long Haul local model provider for T3 Code. Switch with `long-haul provider on|off`.</Description>
  </RegistrationInfo>
  <Triggers>
    <LogonTrigger><Enabled>true</Enabled><UserId>{escape(user)}</UserId></LogonTrigger>
  </Triggers>
  <Principals>
    <Principal id="Author">
      <UserId>{escape(user)}</UserId>
      <LogonType>InteractiveToken</LogonType>
      <RunLevel>LeastPrivilege</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <AllowHardTerminate>true</AllowHardTerminate>
    <StartWhenAvailable>false</StartWhenAvailable>
    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>
    <IdleSettings><StopOnIdleEnd>false</StopOnIdleEnd><RestartOnIdle>false</RestartOnIdle></IdleSettings>
    <AllowStartOnDemand>true</AllowStartOnDemand>
    <Enabled>{str(enabled).lower()}</Enabled>
    <Hidden>false</Hidden>
    <RunOnlyIfIdle>false</RunOnlyIfIdle>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
    <Priority>7</Priority>
    <RestartOnFailure><Interval>PT1M</Interval><Count>3</Count></RestartOnFailure>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>{escape(str(command))}</Command>
      <Arguments>{escape(arguments)}</Arguments>
      <WorkingDirectory>{escape(str(working_directory))}</WorkingDirectory>
    </Exec>
  </Actions>
</Task>
"""


def task_enabled(xml: str) -> bool:
    root = ElementTree.fromstring(xml.encode("utf-16") if xml.lstrip().startswith("<?xml") else xml)
    flag = root.find("t:Settings/t:Enabled", _NS)
    return flag is None or flag.text.strip().lower() == "true"


class WindowsTaskScheduler:
    def _schtasks(self, *args: str, check: bool = True) -> subprocess.CompletedProcess:
        done = subprocess.run(["schtasks.exe", *args], capture_output=True, text=True, errors="replace",
                              creationflags=_NO_WINDOW, check=False)
        if check and done.returncode != 0:
            raise RuntimeError(f"schtasks {' '.join(args[:3])} failed: {(done.stderr or done.stdout).strip()}")
        return done

    def create(self, name: str, xml: str) -> None:
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "task.xml"
            path.write_text(xml, encoding="utf-16")
            self._schtasks("/Create", "/TN", name, "/XML", str(path), "/F")

    def enable(self, name: str) -> None:
        self._schtasks("/Change", "/TN", name, "/ENABLE")

    def disable(self, name: str) -> None:
        self._schtasks("/Change", "/TN", name, "/DISABLE")

    def run(self, name: str) -> None:
        self._schtasks("/Run", "/TN", name)

    def end(self, name: str) -> None:
        self._schtasks("/End", "/TN", name, check=False)

    def delete(self, name: str) -> None:
        if self.export(name) is not None:
            self._schtasks("/Delete", "/TN", name, "/F")

    def export(self, name: str) -> str | None:
        done = self._schtasks("/Query", "/TN", name, "/XML", check=False)
        return done.stdout if done.returncode == 0 and "<Task" in done.stdout else None
