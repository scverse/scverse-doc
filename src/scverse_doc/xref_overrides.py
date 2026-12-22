# SPDX-License-Identifier: MPL-2.0
"""Cross-references to objects documented under another name or role.

A type annotation links to ``{module}.{qualname}`` of the object,
which is often a private path like ``pandas.core.frame.DataFrame``,
while the object is documented as :class:`pandas.DataFrame`.
The config value ``xref_overrides`` maps one to the other:

.. code:: python

   xref_overrides = {
       "pandas.core.frame.DataFrame": "pandas.DataFrame",  # fix qualname
       "numpy.int64": ("py:data", "numpy.int64"),  # fix role
   }

Keys can also be ``(role, name)`` tuples, to only override references with that role.
:data:`DEFAULT_OVERRIDES` are always included.
Entries from `conf.py` that no reference needed are reported after a full build.
``qualname_overrides``, the name in scanpydoc, still works, but is deprecated.

So that annotations from ``if TYPE_CHECKING:`` blocks also link to their full name,
the imports in these blocks are executed before autodoc evaluates a signature.

Objects defined in one module and documented in another (re-exports) are found automatically.
References to their private ``{__module__}.{__qualname__}`` and its members,
and to members of the names in ``xref_overrides`` (any role), are rewritten too.
Sphinx itself only knows these private names for classes, and not for their members.
If `sphinx-codeautolink <https://sphinx-codeautolink.readthedocs.io/>`_ is enabled, its ``codeautolink_inventory_map`` gets the same mappings,
as code examples resolve e.g. ``obj.method`` to ``private.module.Class.method``.
"""

from __future__ import annotations

import ast
import importlib
import inspect
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from functools import cache
from typing import TYPE_CHECKING

from sphinx.ext.intersphinx import InventoryAdapter
from sphinx.util import logging
from sphinx.util.typing import ExtensionMetadata

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping
    from types import ModuleType

    from docutils import nodes
    from sphinx.addnodes import pending_xref
    from sphinx.application import Sphinx
    from sphinx.config import Config
    from sphinx.environment import BuildEnvironment

    type _Key = tuple[str | None, str]

__all__ = ["DEFAULT_OVERRIDES", "setup"]

_logger = logging.getLogger(__name__)

#: Overrides included in addition to the ``xref_overrides`` from `conf.py`.
DEFAULT_OVERRIDES: dict[str, str] = {
    "anndata._core.anndata.AnnData": "anndata.AnnData",
    "matplotlib.axes._axes.Axes": "matplotlib.axes.Axes",
    "pandas.core.frame.DataFrame": "pandas.DataFrame",
    "pandas.core.indexes.base.Index": "pandas.Index",
}


def _normalize[K: str | _Key](mapping: Mapping[K, str | _Key]) -> dict[_Key, _Key]:
    """Make keys and values ``(role, name)`` tuples, with role :data:`None` for any role."""
    return {
        (k if isinstance(k, tuple) else (None, k)): (v if isinstance(v, tuple) else (None, v))
        for k, v in mapping.items()
    }


@cache  # keyed on the module object, so a re-imported module is handled again
def _exec_guarded_imports(module: ModuleType) -> None:
    """Execute the ``if TYPE_CHECKING:`` blocks of a module in its namespace, once."""
    try:
        tree = ast.parse(inspect.getsource(module))
    except (OSError, TypeError, SyntaxError):
        return
    for node in tree.body:
        if not (isinstance(node, ast.If) and ast.unparse(node.test) in {"TYPE_CHECKING", "typing.TYPE_CHECKING"}):
            continue
        for stmt in node.body:  # one by one, so one failing import doesn’t lose the others
            try:
                exec(
                    compile(ast.Module([stmt], type_ignores=[]), module.__file__ or module.__name__, "exec"),
                    module.__dict__,
                )
            except Exception:  # noqa: BLE001
                _logger.debug(f"Failed to execute guarded import {ast.unparse(stmt)!r} in {module.__name__}")


def _resolve_guarded_imports(app: Sphinx, obj: object, bound_method: bool) -> None:
    if isinstance(module_name := getattr(obj, "__module__", None), str) and module_name in sys.modules:
        _exec_guarded_imports(sys.modules[module_name])


def _find_reexports(names: Iterable[str]) -> dict[str, str]:
    """Map ``{__module__}.{__qualname__}`` of objects documented in another module to their documented name.

    Sphinx only knows these for classes (autodoc’s ``:canonical:``), not for functions, type aliases or members.
    Objects documented under another qualname (``Public = _Private``, inherited members) are left out.
    """
    modules: dict[str, ModuleType | None] = {}

    def module(name: str) -> ModuleType | None:
        if name not in modules:
            try:
                modules[name] = importlib.import_module(name)
            except Exception:  # noqa: BLE001  # a class, or a module that fails to import
                modules[name] = None
        return modules[name]

    found: dict[str, str] = {}
    for name in names:
        parts = name.split(".")
        mod_len = next((i for i in range(len(parts) - 1, 0, -1) if module(".".join(parts[:i]))), None)
        if mod_len is None:
            continue
        obj: object = modules[".".join(parts[:mod_len])]
        try:
            for part in parts[mod_len:]:
                obj = getattr(obj, part)
        except Exception:  # noqa: BLE001  # documented without autodoc, or a failing descriptor
            continue
        qualname = ".".join(parts[mod_len:])
        real_module = getattr(obj, "__module__", None)
        if (
            isinstance(real_module, str)
            and real_module != ".".join(parts[:mod_len])
            and getattr(obj, "__qualname__", getattr(obj, "__name__", None)) == qualname
        ):
            found[f"{real_module}.{qualname}"] = name
    return found


def _own_codeautolink_map(app: Sphinx) -> None:
    """Copy the map, so filling it doesn’t change the config value’s shared default."""
    if "sphinx_codeautolink" in app.extensions:
        app.config.codeautolink_inventory_map = dict(app.config.codeautolink_inventory_map)


@dataclass
class _Overrides:
    """The overrides of one build, and which of them were used."""

    overrides: dict[_Key, _Key] = field(default_factory=dict)
    #: Private names of re-exported objects and the Python overrides, to rewrite as prefixes.
    public_names: dict[str, str] = field(default_factory=dict)
    used: set[_Key] = field(default_factory=set)
    resolved_docs: set[str] = field(default_factory=set)

    def init(self, app: Sphinx, config: Config) -> None:
        if config.qualname_overrides:
            _logger.warning("`qualname_overrides` is deprecated, use `xref_overrides`")
            config.xref_overrides = config.qualname_overrides | config.xref_overrides
        self.overrides = _normalize(DEFAULT_OVERRIDES) | _normalize(config.xref_overrides)

    def resolve(
        self, app: Sphinx, env: BuildEnvironment, node: pending_xref, contnode: nodes.TextElement
    ) -> nodes.reference | None:
        """Rewrite the reference, then resolve it locally or leave it to intersphinx."""
        role = f"{node['refdomain']}:{node['reftype']}"
        for key in [(role, node["reftarget"]), (None, node["reftarget"])]:
            if (ref := self.overrides.get(key)) is not None:
                self.used.add(key)
                break
        else:
            if node["refdomain"] != "py" or (public := self.public_name(node["reftarget"])) is None:
                return None
            ref = (None, public)
        new_role, node["reftarget"] = ref
        if new_role is not None:
            node["refdomain"], node["reftype"] = new_role.split(":", 1)
        domain = env.get_domain(node["refdomain"])
        return domain.resolve_xref(env, node["refdoc"], app.builder, node["reftype"], node["reftarget"], node, contnode)

    def public_name(self, name: str) -> str | None:
        """Rewrite the longest prefix of `name` that :attr:`public_names` knows."""
        prefix = name
        while (public := self.public_names.get(prefix)) is None:
            if "." not in prefix:
                return None
            prefix = prefix.rsplit(".", 1)[0]
        if (None, prefix) in self.overrides:
            self.used.add((None, prefix))
        return public + name[len(prefix) :]

    def find_public_names(self, app: Sphinx, env: BuildEnvironment) -> None:
        """Collect re-exported objects and the Python overrides, then fill codeautolink’s map."""
        objects = env.domains.python_domain.objects
        self.public_names = _find_reexports(name for name, e in objects.items() if not e.aliased) | {
            name: new_name
            for (role, name), (new_role, new_name) in self.overrides.items()
            if name != new_name and all(r is None or r.startswith("py:") for r in (role, new_role))
        }
        if "sphinx_codeautolink" not in app.extensions:
            return
        # codeautolink looks names up whole, so map each name with a known prefix, i.e. members too.
        privates = defaultdict(list)
        for private, public in self.public_names.items():
            privates[public].append(private)
        inventory = InventoryAdapter(env).main_inventory
        names = objects.keys() | {name for role, inv in inventory.items() if role.startswith("py:") for name in inv}
        mapping = app.config.codeautolink_inventory_map
        for name in names:
            prefix = name
            while True:  # `pkg.Cls.attr` is under `pkg.Cls.attr`, `pkg.Cls` and `pkg`
                for private in privates.get(prefix, ()):
                    if (key := private + name[len(prefix) :]) not in names:
                        mapping.setdefault(key, name)  # `conf.py`’s entries win
                if "." not in prefix:
                    break
                prefix = prefix.rsplit(".", 1)[0]

    def mark_resolved(self, app: Sphinx, doctree: nodes.document, docname: str) -> None:
        self.resolved_docs.add(docname)

    def report_unused(self, app: Sphinx, exception: Exception | None) -> None:
        # Incremental builds only resolve some documents, so only full builds know what’s unused.
        if exception is not None or not app.env.found_docs <= self.resolved_docs:
            return
        for key in _normalize(app.config.xref_overrides).keys() - self.used:
            _logger.info(f"note: unused xref_overrides entry {key[1] if key[0] is None else key}")


def setup(app: Sphinx) -> ExtensionMetadata:
    """Add the ``xref_overrides`` config value and resolve references with it."""
    app.setup_extension("sphinx.ext.autodoc")
    app.setup_extension("sphinx.ext.intersphinx")
    app.add_config_value("xref_overrides", {}, "env", types=frozenset({dict}))
    app.add_config_value("qualname_overrides", {}, "env", types=frozenset({dict}))  # deprecated alias
    overrides = _Overrides()
    app.connect("config-inited", overrides.init)
    app.connect("autodoc-before-process-signature", _resolve_guarded_imports)
    # Before intersphinx (500), so it resolves the rewritten reference if the domain can’t.
    app.connect("missing-reference", overrides.resolve, priority=499)
    # codeautolink keeps a reference to its map on `builder-inited`, and reads it on `env-updated` (500).
    app.connect("builder-inited", _own_codeautolink_map, priority=499)
    app.connect("env-updated", overrides.find_public_names, priority=499)
    app.connect("doctree-resolved", overrides.mark_resolved)
    app.connect("build-finished", overrides.report_unused)
    return ExtensionMetadata(parallel_read_safe=True)
