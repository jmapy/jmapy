# Copyright (c) 2026 Nathan Zilora
# SPDX-License-Identifier: MIT

"""Sphinx configuration for jmapy's documentation."""

import builtins
import typing
from importlib.metadata import version as _version

import sphinx.util.inspect
import sphinx.util.typing
from docutils import nodes
from sphinx import addnodes
from sphinx.application import Sphinx
from sphinx.ext.autodoc import _generate
from sphinx.ext.autodoc._dynamic import _loader, _type_annotations

from jmapy.models import ID, Date, UTCDate
from jmapy.orm.base import (
    DictReference,
    ListReference,
    NullDictReference,
    NullListReference,
    NullReference,
    ReferenceBase,
)

project = "jmapy"
author = "Nathan Zilora"
release = _version("jmapy")
version = ".".join(release.split(".")[:2])

extensions = [
    "sphinx.ext.autodoc",
    "sphinx.ext.viewcode",
]

# `name` in a docstring links to the object when Sphinx knows it, else is code.
default_role = "py:obj"

# Every directive names :members:, as Sphinx 9 lets a default of "members"
# override a directive's own list.
autodoc_default_options = {
    "undoc-members": True,
    "member-order": "bysource",
    "show-inheritance": True,
}
autodoc_typehints = "signature"
autodoc_class_signature = "separated"
autodoc_preserve_defaults = True

html_theme = "furo"
html_title = f"jmapy {release}"
# Where CI deploys the site: GitHub Pages
html_baseurl = "https://jmapy.github.io/jmapy/"
exclude_patterns = ["_build"]


# Annotations as a reader wants them. The aliases print by name, not as the
# Annotated[...] they expand to; and a property of a data type, which is a
# descriptor such as Reference[Self, str], prints as the value an object has.
_ALIASES = (
    (ID, "jmapy.models.ID"),
    (Date, "jmapy.models.Date"),
    (UTCDate, "jmapy.models.UTCDate"),
)
_stringify = sphinx.util.typing.stringify_annotation


def _stringify_annotation(
    annotation: object,
    /,
    mode: str = "fully-qualified-except-typing",
    *,
    short_literals: bool = False,
) -> str:
    prefix = "~" if mode == "smart" else ""
    for alias, name in _ALIASES:
        if annotation is alias:
            return prefix + name
    origin = typing.get_origin(annotation)
    if isinstance(origin, type) and issubclass(origin, ReferenceBase):
        args = [
            _stringify_annotation(arg, mode, short_literals=short_literals)
            for arg in typing.get_args(annotation)[1:]
        ]
        if issubclass(origin, DictReference):
            text = f"dict[{', '.join(args)}]"
        elif issubclass(origin, ListReference):
            text = f"list[{args[0]}]"
        else:
            text = args[0]
        nullable = issubclass(
            origin, (NullReference, NullListReference, NullDictReference)
        )
        return f"{text} | None" if nullable else text
    return _stringify(annotation, mode, short_literals=short_literals)  # pyright: ignore[reportArgumentType]


# Each module that took the function by name, and Sphinx's own recursion.
for _module in (
    sphinx.util.typing,
    sphinx.util.inspect,
    _generate,
    _loader,
    _type_annotations,
):
    _module.stringify_annotation = _stringify_annotation  # pyright: ignore[reportAttributeAccessIssue]


# Sphinx 9 adds the annotations it reads from source to every class in the module
# of each base of a class it documents, for type comments, which jmapy has none
# of. That puts pydantic.BaseModel's own, as strings, on BaseModel, and pydantic
# then fails to build the next model, as jmapy builds one per data type.
_loader._ensure_annotations_from_type_comments = lambda _obj: None  # noqa: SLF001  # pyright: ignore[reportPrivateUsage]


def _skip_unevaluable_alias(*args: object) -> bool | None:
    """Skip a type alias whose value raises when evaluated, as Sphinx would crash."""
    obj = args[3]
    if isinstance(obj, typing.TypeAliasType):
        try:
            _ = obj.__value__
        except TypeError:
            return True
    return None


# With no class of that name to link to, Sphinx links `list` in an annotation
# to any attribute named list, such as GetResponse.list. Builtins stay text.
_BUILTINS = frozenset(
    name for name, value in vars(builtins).items() if isinstance(value, type)
)


def _unlink_builtins(_app: object, doctree: nodes.document) -> None:
    for node in list(doctree.findall(addnodes.pending_xref)):
        if node.get("refdomain") == "py" and node.get("reftarget") in _BUILTINS:
            node.replace_self(node.children)


# The add-on packages have sites of their own beside this one. A link to one, as
# those under Capabilities in the sidebar are, opens in a new tab.
_ADDON_LINK = 'href="https://jmapy.github.io/jmapy-'


def _in_new_tab(html: str) -> str:
    return html.replace(_ADDON_LINK, f'target="_blank" rel="noopener" {_ADDON_LINK}')


def _open_addons_in_new_tab(
    _app: Sphinx,
    _pagename: str,
    _templatename: str,
    context: dict[str, typing.Any],
    _doctree: object,
) -> None:
    # The sidebar: the theme makes it from toctree(), which it calls after this.
    toctree = context.get("toctree")
    if toctree is not None:
        context["toctree"] = lambda **options: _in_new_tab(toctree(**options))
    # The page: the contents on the front page, and any link in the text.
    if "body" in context:
        context["body"] = _in_new_tab(context["body"])


def setup(app: Sphinx) -> None:
    _ = app.connect("autodoc-skip-member", _skip_unevaluable_alias)
    _ = app.connect("doctree-read", _unlink_builtins)
    # Before the theme's own handler, which runs at the default priority
    _ = app.connect("html-page-context", _open_addons_in_new_tab, priority=400)
