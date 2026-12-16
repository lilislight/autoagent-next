"""Packaging and public export invariants for autoagent-host."""

from __future__ import annotations

from importlib import resources
from pathlib import Path

import autoagent
from autoagent import host


def test_namespace_package_and_py_typed_invariants() -> None:
    assert getattr(autoagent, "__file__", None) is None
    host_file = Path(host.__file__)
    assert (host_file.parent / "py.typed").is_file()
    assert resources.files("autoagent.host").joinpath("py.typed").is_file()


def test_public_exports_are_complete() -> None:
    assert isinstance(host.__version__, str) and host.__version__
    for symbol in host.__all__:
        assert hasattr(host, symbol), f"Missing exported symbol {symbol!r}"
