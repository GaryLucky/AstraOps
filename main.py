#!/usr/bin/env python3
"""Root launcher for AstraOps — click Run in VS Code or run `python main.py`."""
from __future__ import annotations

from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
import sys

def load_source_package() -> None:
    """Expose the checkout's flat source directory under its installed package name."""
    if "astraops" in sys.modules:
        return

    source = Path(__file__).resolve().parent / "backend" / "agent" / "src"
    spec = spec_from_file_location(
        "astraops", source / "__init__.py", submodule_search_locations=[str(source)],
    )
    if spec is None or spec.loader is None:
        raise ImportError(f"Could not locate the AstraOps source package at {source}")
    package = module_from_spec(spec)
    sys.modules[spec.name] = package
    try:
        spec.loader.exec_module(package)
    except BaseException:
        del sys.modules[spec.name]
        raise

if __name__ == "__main__":
    load_source_package()
    from astraops.host.cli import main_sync

    main_sync()
