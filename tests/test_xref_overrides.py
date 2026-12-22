# SPDX-License-Identifier: MPL-2.0
"""Overridden qualnames and guarded imports in annotations."""

from __future__ import annotations

import sys
from importlib.util import find_spec
from textwrap import dedent
from types import ModuleType
from typing import TYPE_CHECKING

import pytest
from sphinx.testing.util import SphinxTestApp

from scverse_doc.xref_overrides import _exec_guarded_imports

if TYPE_CHECKING:
    from pathlib import Path

HAS_CODEAUTOLINK = find_spec("sphinx_codeautolink") is not None

MODULE = '''\
from __future__ import annotations
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from fractions import Fraction
    from does_not_exist import Nothing

from qo_impl import Impl, Num  # re-exported: Sphinx knows `qo_impl.Impl`, but not `qo_impl.Num`


class _Private:
    """Documented as Public."""


Public = _Private


def f(a: Fraction, b: _Private) -> None:
    """Use both."""
'''

IMPL = '''\
type Num = int | float


class Impl:
    """A class re-exported by ``qo_mod``."""

    def m(self, x: Num) -> None:
        """A member."""
'''


@pytest.fixture
def build(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[str, str, str]:
    """Build a page documenting :data:`MODULE`, and return its HTML, status, and warnings."""
    (tmp_path / "qo_mod.py").write_text(MODULE)
    (tmp_path / "qo_impl.py").write_text(IMPL)
    (tmp_path / "conf.py").write_text(
        f"EXTRA = {['sphinx_codeautolink'] if HAS_CODEAUTOLINK else []}\n"
        + dedent("""\
        extensions = ["scverse_doc.xref_overrides", *EXTRA]
        nitpicky = True
        xref_overrides = {
            "qo_mod._Private": "qo_mod.Public",
            "qo_mod.Unused": "qo_mod.Public",
            ("py:class", "qo_mod.Label"): ("std:ref", "label"),
        }
        """)
    )
    (tmp_path / "index.rst").write_text(
        """\
.. autoclass:: qo_mod.Public
.. autofunction:: qo_mod.f
.. autotype:: qo_mod.Num
.. autoclass:: qo_mod.Impl
   :members:

.. Documented without autodoc: not importable, and not an attribute.
.. py:function:: nowhere.f
.. py:function:: qo_mod.missing
.. py:attribute:: qo_mod.Public.x

:attr:`qo_mod._Private.x`

.. code:: python

   from qo_mod import Impl
   Impl().m()

.. _label:
Section
=======

:class:`qo_mod.Label`
"""
    )
    monkeypatch.syspath_prepend(tmp_path)
    monkeypatch.delitem(sys.modules, "qo_mod", raising=False)
    monkeypatch.delitem(sys.modules, "qo_impl", raising=False)
    app = SphinxTestApp("html", srcdir=tmp_path)
    try:
        app.build()
    finally:
        app.cleanup()
    return (app.outdir / "index.html").read_text(), app.status.getvalue(), app.warning.getvalue()


def test_override(build: tuple[str, str, str]) -> None:
    html, _, warnings = build
    assert 'href="#qo_mod.Public"' in html
    assert "_Private" not in warnings
    # a member of an overridden name
    assert 'href="#qo_mod.Public.x"' in html
    # the type hint in `Impl.m`’s signature
    assert 'href="#qo_mod.Num"' in html
    assert "qo_impl" not in warnings
    if HAS_CODEAUTOLINK:  # `m` resolves to `qo_impl.Impl.m`, which only the map knows
        assert '<a class="sphinx-codeautolink-a" href="index.html#qo_mod.Impl.m"' in html


def test_override_role(build: tuple[str, str, str]) -> None:
    html, _, warnings = build
    assert 'href="#label"' in html
    assert "Label" not in warnings


def test_guarded_import(build: tuple[str, str, str]) -> None:
    _, _, warnings = build
    # resolved to the full name (there’s no inventory to link it to)
    assert "reference target not found: fractions.Fraction" in warnings


def test_guarded_import_no_source() -> None:
    _exec_guarded_imports(ModuleType("no_source"))  # doesn’t raise


def test_deprecated_name(tmp_path: Path) -> None:
    (tmp_path / "conf.py").write_text('extensions = ["scverse_doc.xref_overrides"]\nqualname_overrides = {"a": "b"}\n')
    app = SphinxTestApp("html", srcdir=tmp_path)
    app.cleanup()
    assert app.config.xref_overrides == {"a": "b"}
    assert "`qualname_overrides` is deprecated" in app.warning.getvalue()


def test_unused(build: tuple[str, str, str]) -> None:
    _, status, _ = build
    assert "note: unused xref_overrides entry qo_mod.Unused" in status
    assert "qo_mod._Private" not in status
