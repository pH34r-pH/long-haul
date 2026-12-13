"""`long-haul provider install | on | off | status | unload | uninstall` (and `serve` for the task)."""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

from .layout import Layout


def add_commands(parent) -> None:
    provider = parent.add_parser("provider", help="offer local models to T3 Code; install once, then switch on or off")
    actions = provider.add_subparsers(dest="action", required=True)

    def common(command):
        command.add_argument("--root", type=Path, help="install folder (default %%LOCALAPPDATA%%\\LongHaul\\provider)")
        command.add_argument("--t3-settings", type=Path, help="T3 settings file (default ~/.t3/userdata/settings.json)")
        return command

    install = common(actions.add_parser("install", help="install or update; the provider stays off until `on`"))
    install.add_argument("--config", type=Path, required=True, help="provider configuration JSON")
    install.add_argument("--pi", type=Path, help="use this existing pi or pi.cmd instead of installing Pi")
    install.add_argument("--runtime", choices=("venv", "current"), default="venv",
                         help="venv: private gateway environment in the install folder (default); current: this Python")
    install.add_argument("--source", type=Path, help="Long Haul source folder for the private environment")
    install.add_argument("--replace-legacy", action="store_true",
                         help="retire the earlier single-model 'Long Haul Fleet model' task and T3 entry")
    common(actions.add_parser("on", help="start the provider and show it in T3"))
    common(actions.add_parser("off", help="stop the provider and its model and hide it in T3; it stays installed"))
    common(actions.add_parser("unload", help="cancel startup, stop the model or retry cleanup while the provider stays on"))
    status = common(actions.add_parser("status", help="show whether the provider is on and what it is running"))
    status.add_argument("--json", action="store_true")
    uninstall = common(actions.add_parser("uninstall", help="turn off and remove everything install added"))
    uninstall.add_argument("--restore-legacy", action="store_true",
                           help="put back the single-model provider that install --replace-legacy retired")
    common(actions.add_parser("serve", help="run the gateway in the foreground (the scheduled task uses this)"))


def _scheduler():
    if os.name != "nt":
        raise SystemExit("long-haul provider currently supports Windows only")
    from .scheduler import WindowsTaskScheduler

    return WindowsTaskScheduler()


def _gateway_lines(report: dict) -> list[str]:
    lines: list[str] = []
    gateway = report.get("gateway")
    if report["on"] and not gateway:
        lines.append("Gateway: not running (see logs\\gateway.log)")
    backend = gateway.get("backend") if isinstance(gateway, dict) else None
    if backend:
        lines.append(f"Loaded: {backend['model']} ({backend['state']}" + (f", pid {backend['pid']}" if backend.get("pid") else "") + ")")
        if backend["state"] == "stop_unconfirmed":
            lines.append("The gateway still holds the model slot. Retry with long-haul provider unload.")
    elif gateway:
        lines.append("Loaded: no model (one starts on the first request)")
    return lines


def _describe(report: dict) -> str:
    if not report.get("installed"):
        return f"Long Haul provider: not installed ({report['root']})"
    lines = [f"Long Haul provider: {'ON' if report['on'] else 'OFF'}  (127.0.0.1:{report['port']}, {report['root']})"]
    t3 = report["t3"]
    shown = "visible" if t3["enabled"] else "hidden"
    lines.append(f"T3: {'registered as ' + repr(t3['instance']) + ', ' + shown if t3['registered'] else 'not registered'}")
    admission = report.get("admission")
    if admission:
        lines.append(f"Admission: {'admitted' if admission['admitted'] else 'deferred'} ({admission['reason']})")
    lines.extend(_gateway_lines(report))
    lines.append("Models:")
    for model in report["models"]:
        marker = "*" if model["id"] == report["default_model"] else " "
        lines.append(f"  {marker} {model['id']:<24} {model['label']}  ({model['context']:,} tokens, {model['backend']})")
    return "\n".join(lines)


def run(args: argparse.Namespace) -> int:
    from . import lifecycle, t3_settings

    layout = Layout(args.root.resolve()) if args.root else Layout.default()
    settings = args.t3_settings or t3_settings.default_path()
    try:
        if args.action == "serve":
            from .gateway import serve

            return serve(layout)
        if args.action == "unload":
            print("unloaded the running model" if lifecycle.unload(layout=layout) else "no model was loaded")
            return 0
        scheduler = _scheduler()
        if args.action == "install":
            options = lifecycle.InstallOptions(pi=args.pi, runtime=args.runtime, source=args.source,
                                               replace_legacy=args.replace_legacy)
            report = lifecycle.install(args.config, layout=layout, settings=settings, scheduler=scheduler,
                                       options=options)
            print(json.dumps(report, indent=2))
            print(f"Installed and off. Turn it on with: {report['commands']['on']}")
            return 0
        if args.action == "uninstall":
            print(json.dumps(lifecycle.uninstall(layout=layout, settings=settings, scheduler=scheduler,
                                                 restore_legacy=args.restore_legacy), indent=2))
            return 0
        command = {"on": lifecycle.turn_on, "off": lifecycle.turn_off, "status": lifecycle.status}[args.action]
        report = command(layout=layout, settings=settings, scheduler=scheduler)
        print(json.dumps(report, indent=2) if getattr(args, "json", False) else _describe(report))
        return 0
    except (lifecycle.ProviderError, ValueError, TypeError, OSError, RuntimeError,
            subprocess.CalledProcessError) as error:
        print(f"long-haul provider {args.action}: {error}", file=sys.stderr)
        return 2
