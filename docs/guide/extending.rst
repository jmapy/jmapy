Writing a capability
====================

jmapy ships the core protocol and a few extensions. Every other JMAP capability,
whether from an RFC or from one server's private API, is written the same way:
data types that describe the objects, and a capability class that tells the
session about them. This page builds one for a made-up notes service,
``urn:example:notes``.

Packaging
---------

A capability is usually a package of its own, as ``jmapy-mail`` is. It installs
into jmapy's namespace, so that users import it as ``jmapy.capability.notes``,
next to ``jmapy.capability.core``. This works because ``jmapy`` and
``jmapy.capability`` are *namespace packages* (PEP 420): directories without an
``__init__.py``, which Python merges across every installed package that
contributes to them.

Layout
~~~~~~

.. code-block:: text

   jmapy-notes/
       pyproject.toml
       src/
           jmapy/                 # no __init__.py
               capability/        # no __init__.py
                   notes/
                       __init__.py    # NotesCapability
                       note.py        # Note, and the types only Note uses
                       py.typed       # empty: tells type checkers to read your hints

The two missing ``__init__.py`` files matter. With one in ``jmapy/``, your package
claims ``jmapy`` for itself, and Python stops looking anywhere else: importing
``jmapy.capability.core`` then fails with ``No module named
'jmapy.capability.core'``. Your own package, ``notes/``, is an ordinary package and
does have an ``__init__.py``.

By convention, the capability class lives in ``__init__.py`` and each data type in
its own module.

``pyproject.toml``
~~~~~~~~~~~~~~~~~~

.. code-block:: toml

   [project]
   name = "jmapy-notes"
   version = "0.1.0"
   description = "The urn:example:notes capability for jmapy"
   requires-python = ">=3.12"
   dependencies = [
       "jmapy>=1.0",
       "pydantic>=2.12",   # imported directly, for the settings models
   ]

   [build-system]
   requires = ["uv_build>=0.11.6,<0.12"]
   build-backend = "uv_build"

   [tool.uv.build-backend]
   module-root = "src"
   # Dotted: the wheel ships only src/jmapy/capability/notes/, and leaves
   # jmapy/ and jmapy/capability/ as namespaces shared with jmapy itself.
   module-name = "jmapy.capability.notes"

The dotted ``module-name`` is what makes this a namespace package. With it,
``uv build`` refuses to build if ``src/jmapy/`` or ``src/jmapy/capability/`` has
an ``__init__.py``, which catches the mistake above. Don't add
``namespace = true``: it builds the same wheel, but quietly leaves a stray
``__init__.py`` out instead of refusing. The file then still breaks imports
whenever you run from source.

If you lint with ruff's ``INP`` rules, ignore ``INP001``, which asks for exactly
those missing ``__init__.py`` files.

To check the result, build it and import both packages from the project's
environment:

.. code-block:: console

   $ uv build
   $ uv run python -c "import jmapy.capability.notes, jmapy.capability.core"

Defining a data type
--------------------

A data type is declared much like a dataclass or a SQLAlchemy model: one class
attribute per property.

.. code-block:: python

   from typing import ClassVar, Self

   from jmapy.cache import CachableDataType
   from jmapy.models import ID, UTCDate
   from jmapy.orm.base import (
       DataType,
       ListReference,
       NullListReference,
       NullReference,
       Reference,
   )
   from jmapy.orm.filtering import FilterCondition
   from jmapy.orm.query import QueryableData
   from jmapy.orm.set import SettableData


   class Attachment(DataType):
       """A file attached to a note: an object inside another, with no methods."""

       blob_id: Reference[Self, ID] = Reference(ID)
       name: NullReference[Self, str] = NullReference(str, default=None)


   class Note(CachableDataType, QueryableData, SettableData, DataType):
       """A note of the urn:example:notes capability."""

       __data_type_name__: ClassVar[str] = "x:Note"

       id: Reference[Self, ID] = Reference(ID, init=False)  # pyright: ignore[reportIncompatibleVariableOverride]
       title: Reference[Self, str] = Reference(str)
       tags: ListReference[Self, str] = ListReference(str)
       body: NullReference[Self, str] = NullReference(str, default=None)
       attachments: NullListReference[Self, Attachment] = NullListReference(
           Attachment, default=None
       )
       updated: Reference[Self, UTCDate] = Reference(UTCDate, init=False)

       @classmethod
       def text_contains(cls, text: str) -> FilterCondition:
           """Match the notes with `text` in their title or body."""
           return FilterCondition("text", text)

Here is what each part does.

**The bases give the methods.** Each JMAP method comes from a mixin, and a type
inherits the ones its specification defines:

========================  ===========================================
Mixin                     Adds
========================  ===========================================
``GettableData``          ``get``
``ChangableData``         ``changes``
``SettableData``          ``set``
``QueryableData``         ``query``
``QueryChangableData``    ``query_changes``
``CopyableData``          ``copy``
========================  ===========================================

`~jmapy.cache.CachableDataType` combines ``get`` and ``changes``, which a
repository needs. ``DataType`` comes last. A type nested inside another, such as
``Attachment``, has no methods, so it subclasses ``DataType`` alone.

**The name.** The server knows the type as ``__data_type_name__``, or the class
name if you don't set one. Method names are built from it: ``x:Note/get``.

**The properties.** Each property is a descriptor, typed by what it holds:

================================  ========================
Descriptor                        Value
================================  ========================
``Reference(T)``                  ``T``
``NullReference(T)``              ``T | None``
``ListReference(T)``              ``list[T]``
``NullListReference(T)``          ``list[T] | None``
``DictReference(K, V)``           ``dict[K, V]``
``NullDictReference(K, V)``       ``dict[K, V] | None``
================================  ========================

``T`` can be another data type, as ``Attachment`` is here. Two keyword arguments
matter when you create objects. ``default=`` makes a property optional, and
``init=False`` marks one the server sets, such as ``id`` and ``updated``, so it
can't be passed at all. As in a dataclass, properties without a default come
first. ``id`` needs the ``pyright: ignore`` because it narrows the declaration it
inherits from ``CachableDataType``.

Property names are converted to camelCase for the server (``blob_id`` is
``blobId``), and a trailing underscore is dropped. Pass ``alias=`` for a name
that doesn't follow the rule.

**Filter helpers.** ``Note.title == "x"`` already works for filtering by
equality. A filter condition JMAP names differently from any property, such as
``text``, gets a classmethod that returns a ``FilterCondition``.

Properties the server sends that you didn't declare are kept, so a server that
adds properties doesn't break your type.

Using the standard methods
--------------------------

The inherited methods work without further code:

.. code-block:: python

   response = await session.execute(
       Note.query(
           filter=Note.text_contains("milk"),
           sort=[Note.title]
       )
       .then(
           lambda found: Note.get(
               found.ids,
               properties=[Note.title, Note.tags]
           )
       )
   )
   query, got = response.expect_all()

   response = await session.execute(
       Note.set(
           create={"groceries": Note(title="Groceries", tags=["home"])}
       )
   )

   notes = await session.add_repo(Note)

Changing a standard method
--------------------------

Some specifications add arguments to a standard method, as RFC 8621 adds
``fetchTextBodyValues`` to ``Email/get``. Override the method and build its call
yourself. Say ``x:Note/get`` takes a ``renderMarkdown`` argument:

.. code-block:: python

   from collections.abc import Iterable
   from typing import Any, override

   from jmapy.orm import GetResponse
   from jmapy.orm.base import (
       DEFAULT,
       DEFAULT_ACCOUNT,
       MethodCall,
       MethodChain,
       ReferenceBase,
       bind_arg,
   )


   class Note(CachableDataType, QueryableData, SettableData, DataType):
       ...  # the properties above

       @override
       @classmethod
       def get(
           cls,
           ids: Iterable[ID] | ReferenceBase[Any, list[ID]] | None = None,
           properties: Iterable[str | ReferenceBase[Self, Any]]
           | None
           | ListReference[Any, str] = None,
           account_id: ID | Reference[Any, ID] | DEFAULT_ACCOUNT = DEFAULT,
           render_markdown: bool | None = None,  # new keyword arguement for Note
       ) -> MethodChain[GetResponse[Self]]:
           """Fetch notes, with their bodies rendered to HTML if `render_markdown`."""
           if isinstance(properties, Iterable):
               properties = [p if isinstance(p, str) else p.attr_name for p in properties]
           return MethodChain(
               [
                   MethodCall(
                       "x:Note/get",
                       {
                           **bind_arg("accountId", account_id),
                           **bind_arg("ids", ids, keep_none=True),
                           **bind_arg("properties", properties),
                           **bind_arg("renderMarkdown", render_markdown),
                       },
                       cls.__new_call_id__(),
                       GetResponse[cls],
                       None,
                   )
               ]
           )

A `~jmapy.orm.base.MethodCall` has five parts:

1. The method name.
2. The arguments, under their JMAP names. ``bind_arg`` builds each one: it leaves
   out ``None``, converts values to JSON, and sends a result reference as
   ``#name``. ``keep_none=True`` sends ``None`` as ``null`` instead, which for
   ``ids`` means "every object".
3. A call id. ``cls.__new_call_id__()`` makes one that is unique in the request.
4. The class the response is read into.
5. A tag, normally ``None``; ``.tag()`` sets it later.

Keep the parameters the base method has, in the same order, and add yours after
them, so callers can use ``Note.get`` like any other ``get``. Pyright then
accepts the override as it is.

To restrict a method instead, override it with fewer parameters and call
``super()``. `~jmapy.capability.principals.ShareNotification.set` does this to
accept only ``destroy``, as the server refuses everything else. Pyright reports
such an override as incompatible, which it is, so it needs
``# pyright: ignore[reportIncompatibleMethodOverride]``.

Adding a method of your own
---------------------------

A method that isn't one of the standard six needs a response type and a
classmethod. Say ``x:Note/archive`` hides notes from queries without destroying
them. Define its response type in the same module, before ``Note``:

.. code-block:: python

   from jmapy.orm import ResponseType, SetError
   from jmapy.orm.base import NullDictReference


   class NoteArchiveResponse(ResponseType):
       """The answer to an x:Note/archive call."""

       account_id: Reference[Self, ID] = Reference(ID)
       archived: ListReference[Self, ID] = ListReference(ID)
       not_archived: NullDictReference[Self, ID, SetError] = NullDictReference(
           ID, SetError, default=None
       )


   class Note(CachableDataType, QueryableData, SettableData, DataType):
       ...  # the properties above

       @classmethod
       def archive(
           cls,
           ids: Iterable[ID] | ReferenceBase[Any, list[ID]],
           account_id: ID | Reference[Any, ID] | DEFAULT_ACCOUNT = DEFAULT,
       ) -> MethodChain[NoteArchiveResponse]:
           """Archive the notes `ids`."""
           return MethodChain[NoteArchiveResponse](
               [
                   MethodCall(
                       "x:Note/archive",
                       {
                           **bind_arg("accountId", account_id),
                           **bind_arg("ids", ids),
                       },
                       cls.__new_call_id__(),
                       NoteArchiveResponse,
                       None,
                   )
               ]
           )

It chains and types like any other method:

.. code-block:: python

   response = await session.execute(
       Note.query(
           filter=Note.text_contains("2025")
       )
       .then(
           lambda found: Note.archive(found.ids)
       )
   )
   query, archive = response.expect_all()
   print(archive.archived)

The session finds the capability a call belongs to from the type in its method
name, ``x:Note``. Two cases need more:

- A method that another capability adds to your type, as RFC 9404 adds
  ``Blob/get`` to core's ``Blob``, passes ``capability="urn:..."`` to
  ``MethodCall``.
- A call about other types, as ``Blob/lookup`` is about the types it searches,
  passes their names in ``refers_to=``, so the request also uses their
  capabilities.

The capability class
--------------------

The capability class names the URN, the settings models for the session resource,
and the data types:

.. code-block:: python

   from collections.abc import AsyncGenerator, Sequence
   from contextlib import asynccontextmanager
   from typing import TYPE_CHECKING, ClassVar, override

   from pydantic import BaseModel
   from pydantic.alias_generators import to_camel

   from jmapy.capability.base import CapabilityType
   from jmapy.capability.notes.note import Note
   from jmapy.orm.base import DataType

   if TYPE_CHECKING:
       from jmapy.session import JMAPSession


   class NotesAccountSettings(BaseModel):
       """What the session resource says of the capability in each account."""

       model_config = {"alias_generator": to_camel}
       max_notes: int | None = None


   class NotesCapability[S: JMAPSession](
       CapabilityType[S, BaseModel, NotesAccountSettings]
   ):
       URN: ClassVar[str] = "urn:example:notes"
       SessionInformation: ClassVar[type[BaseModel]] = BaseModel
       AccountInformation: ClassVar[type[BaseModel]] = NotesAccountSettings
       DATA_TYPES: Sequence[type[DataType]] = (Note,)

       def __init__(self, session: S) -> None:
           self.session = session

       @override
       @asynccontextmanager
       async def lifespan(self) -> AsyncGenerator[None]:
           # Set up anything the capability needs for the session's lifetime here.
           yield

``SessionInformation`` and ``AccountInformation`` parse what the session resource
says of the capability, server-wide and per account. Use ``BaseModel`` for one
that says nothing.

Start a session with it, and the session registers its data types:

.. code-block:: python

   async with start_session(login, NotesCapability) as session:
       notes = session.capability(NotesCapability)
       print(notes.account_settings(account_id).max_notes)

To refuse a request before it is sent, for example one over a limit of your
capability, override ``check_request(methods)`` and raise, typically
`~jmapy.errors.JMAPYLimitError`. The session calls it for each capability the
request uses, in the order of their URNs, once the default accounts are filled
in.
