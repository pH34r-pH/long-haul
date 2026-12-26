"""Where an installed provider keeps its files. Everything lives under one root, so uninstall is one delete."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class Layout:
    root: Path

    @classmethod
    def default(cls) -> Layout:
        base = os.environ.get("LOCALAPPDATA")
        return cls(Path(base) / "LongHaul" / "provider" if base else Path.home() / ".local" / "share" / "long-haul" / "provider")

    @property
    def config(self) -> Path:
        return self.root / "config.json"

    @property
    def manifest(self) -> Path:
        return self.root / "manifest.json"

    @property
    def state(self) -> Path:
        return self.root / "state"

    @property
    def logs(self) -> Path:
        return self.root / "logs"

    @property
    def agent(self) -> Path:
        return self.root / "pi-agent"

    @property
    def venv(self) -> Path:
        return self.root / "venv"

    @property
    def pi(self) -> Path:
        return self.root / "pi"

    @property
    def backups(self) -> Path:
        return self.root / "backups"

    @property
    def gateway_key(self) -> Path:
        return self.state / "gateway.key"

    @property
    def gateway_state(self) -> Path:
        return self.state / "gateway.json"

    @property
    def t3_backup(self) -> Path:
        return self.backups / "t3-settings.before-install.json"

    def ensure(self) -> None:
        for folder in (self.state, self.logs, self.agent, self.backups):
            folder.mkdir(parents=True, exist_ok=True)
