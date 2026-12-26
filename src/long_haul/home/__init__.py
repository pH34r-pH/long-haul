"""Long Haul Home: private, local AI for everyday people.

This package is the consumer product. It deliberately has no dependency on the operator
integrations (`long_haul.bridge`, Fleet, Azure, tailnet, or "contribute compute"): everything
the person sees happens on this PC, and `tests/test_home_server.py` enforces that boundary.

Entry point: ``python -m long_haul.home`` (add ``--fixture`` for the scripted, hardware-free mode).
"""
from __future__ import annotations

__all__ = ["__version__"]

__version__ = "0.1.0"
