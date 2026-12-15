Requests and responses
======================

This page covers building requests, reading what comes back, and the checks
jmapy makes on the way. :doc:`quickstart` explains what ``.then`` does behind the
scenes; read that first.

Data types
----------

A data type is a class whose properties are descriptors, much like SQLAlchemy's
mapped columns. Used on the class, a property describes the property itself, for
building filters, sort orders, property lists and patches. Used on an instance, it
is the value the server sent.

.. code-block:: python

   Email.subject == "Hello"     # a FilterCondition, for a /query
   Email.received_at.attr_name  # "receivedAt", the name the server uses
   email.subject                # the subject of a fetched email: str | None

Python names are snake_case, and jmapy converts them to the camelCase names JMAP
uses. A trailing underscore is dropped, so ``Email.from_`` is ``from`` on the wire.

Each JMAP method the type supports is a classmethod that returns a
`~jmapy.orm.base.MethodChain`: ``get``, ``changes``, ``set``, ``query``,
``query_changes`` and ``copy``. Arguments are named as in the RFC, in snake_case.

Chaining calls
--------------

``chain.then(lambda previous: ...)`` adds a call that uses the result of the call
before it. Attributes of ``previous`` are references, which the server replaces
with values when it runs the call:

.. code-block:: python

   response = await session.execute(
       Email.changes(
           since_state=state
       )
       .then(
           lambda changes: Email.get(
               changes.created,
               properties=[Email.subject]
           )
       )
   )

A few rules apply:

- JMAP allows a reference only as a whole argument of a call. A filter can't
  contain one.
- ``.then(other_chain)`` appends calls that don't use the previous result.
- ``.tag("name")`` labels the last call in a chain, so that
  ``response.get(..., tag="name")`` can find it when the request has two calls
  of the same type.
- Each call gets its call id when it is built. Putting one chain into a request
  twice would repeat ids, so ``execute`` refuses it: build the call again instead.

Reading responses
-----------------

``session.execute`` returns a `~jmapy.response.Response`. There are three ways to
read it, depending on how you want errors handled:

.. code-block:: python

   changes, got = response.expect_all()    # every response, typed, in order
   changes = response.expect_first()       # just the first

   got = response.get(GetResponse[Email])  # the response, or its error as a value
   if isinstance(got, MethodError):
       print(got.details["type"])          # such as "requestTooLarge"
   else:
       print(got.list)

``expect_all()`` and ``expect_first()`` raise `~jmapy.errors.JMAPYMethodError` if
a call failed. Use them when a failure means you can't go on.

``get(ResponseType)`` returns a failed call as a `~jmapy.errors.MethodError`
instead. Its ``details`` is typed with the errors that method can return, such as
``stateMismatch`` for a ``/set``, so a type checker can tell which ones you have
handled.

Some calls make the server add a response of its own, under the same call id. A
``/copy`` with ``on_success_destroy_original=True`` adds the ``/set`` that
destroys the originals, and an ``EmailSubmission/set`` with
``on_success_update_email`` adds an ``Email/set``. ``expect_all()`` and
``expect_first()`` give each call's own response. Read the added one with
``response.implicit(SetResponse[Email])``, which takes ``tag=`` as ``get`` does.

Errors that concern the whole request raise exceptions from `jmapy.errors`:
`~jmapy.errors.JMAPYRequestError` for an HTTP error status (and its subclass
`~jmapy.errors.JMAPYAuthenticationError` for 401 and 403),
`~jmapy.errors.JMAPYConnectionError` when the connection drops, and
`~jmapy.errors.JMAPYResponseError` when the server's answer isn't valid JMAP or
leaves a call unanswered.

Filtering and sorting
---------------------

Filters are built from properties and combined with ``and_``, ``or_`` and
``not_``, as in SQLAlchemy:

.. code-block:: python

   from jmapy.orm.filtering import Comparator, and_, not_, or_

   response = await session.execute(
       Email.query(
           filter=and_(
               Email.in_mailbox(inbox_id),
               not_(Email.has_keyword("$seen")),
               or_(
                   Email.text_contains("invoice"),
                   Email.subject == "Receipt"
               )
           ),
           sort=[
               Comparator(Email.received_at.attr_name, is_ascending=False),
               Email.subject
           ],
           limit=50
       )
   )

``Type.prop == value`` filters on a property that JMAP lets you filter by
equality. Many filters have names of their own in the RFCs, such as ``inMailbox``
or ``text``; data types provide those as classmethods, like ``Email.in_mailbox``
and ``Email.text_contains``. A property in ``sort`` sorts ascending; use a
``Comparator`` to sort descending or by a collation.

Creating, updating and destroying
---------------------------------

All three happen in one ``/set`` call. ``Note`` is the example type from
:doc:`extending`.

.. code-block:: python

   response = await session.execute(
       Note.set(
           create={"new": Note(title="Groceries", tags=["home"])},
           update={note_id: {Note.title: "Old groceries"}},
           destroy=[stale_id]
       )
   )
   result = response.expect_first()

   for failed_id, error in (result.not_updated or {}).items():
       print(failed_id, error.type, error.description)

``create`` maps a creation id of your choosing (``"new"``) to the object. The
server answers with the real id under the same key in ``created``. A failure of
one object doesn't fail the call: it is reported in ``not_created``,
``not_updated`` or ``not_destroyed`` as a `~jmapy.orm.SetError`. The server
leaves out empty maps, which then read as None.

Pass ``if_in_state=`` to make the whole call fail with ``stateMismatch`` if the
objects changed since you read them.

Patches
~~~~~~~

An update replaces the properties it names. To change part of a property, such as
one keyword of an email, subscript the property. jmapy escapes the key for you:

.. code-block:: python

   response = await session.execute(
       Email.set(
           update={
               email_id: {
                   Email.keywords["$seen"]: True,
                   "mailboxIds/" + trash_id: None
               }
           }
       )
   )

A string path works too, as the second entry shows. ``None`` removes the entry.
Arrays can only be replaced whole.

Creation ids across requests
~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Within one request, a later call can refer to an object an earlier ``/set``
created as ``"#new"``. Across requests, pass the first response's
``created_ids`` to the next request:

.. code-block:: python

   made = await session.execute(
       Note.set(
           create={"new": note}
       ),
       created_ids={}
   )
   await session.execute(
       Note.set(
           destroy=["#new"]
       ),
       created_ids=made.created_ids
   )

Dates
-----

JMAP has two date formats. A property typed `~jmapy.models.UTCDate`, or plain
``datetime``, is converted to UTC and sent with ``Z``. A property typed
`~jmapy.models.Date` keeps its offset, as an email's ``sentAt`` keeps the
sender's. Both are ``datetime`` to a type checker. A patch keyed by the property,
such as ``{Email.sent_at: moment}``, keeps the offset too. A naive datetime has no
offset to send, so jmapy raises ``ValueError`` for one.

Fetching every page
-------------------

A server returns at most ``maxObjectsInGet`` objects per ``/get``, and a
``/query`` returns at most ``limit`` ids. ``response.paginate(Type)`` hides this:
it yields every object, sending more requests as your loop asks for them.

.. code-block:: python

   response = await session.execute(
       Email.query(
           filter=Email.in_mailbox(inbox_id),
           limit=100
       )
       .then(
           lambda found: Email.get(
               found.ids,
               properties=[Email.subject]
           )
       )
   )
   async for email in response.paginate(Email):
       print(email.subject)

What paginate needs
~~~~~~~~~~~~~~~~~~~

**A response from** ``session.execute``, **in a running session.**
    It sends requests of its own, so iterate it before the session ends. It is an
    async generator: use ``async for``. Stopping early stops fetching.

**A** ``/get`` **of the type in the request.**
    It reads the first ``/get`` of ``Type``; if the request has several, pick one
    with ``tag=``. It raises ``ValueError`` if there is none. Without more pages,
    this ``/get`` is all ``paginate`` yields.

**A** ``/query`` **feeding that** ``/get``, **to go past the first page.**
    This is the usual case: ``Type.get(found.ids)``, where ``found`` is a
    ``/query`` in the same request. For each further page, ``paginate`` sends
    that query again with every argument you gave it (the filter, the sort, and
    any of the type's own, such as ``collapse_threads``), except ``position``,
    ``anchor``, ``anchor_offset`` and ``limit``, which it sets itself. With it
    goes a copy of your ``/get``, still asking for the same ``properties``, for
    the ids that page gives. It stops when the results run out.

    The query's ``limit`` becomes the page size (at most ``maxObjectsInGet``,
    which is also the size if you gave no limit). So ``limit`` sets how many are
    fetched at a time, not how many in total. The ``/get`` must refer to
    ``found.ids`` itself, not to a part of it.

    Without such a ``/query``, ``paginate`` has less to go on:

    ``Type.get()``, with no ids (every object)
        If the server returned a full ``maxObjectsInGet`` page, or refused the
        call as ``requestTooLarge``, ``paginate`` fetches the rest through a
        ``/query`` of every object, with no filter, which it makes itself. The
        type must support ``/query`` for this; otherwise ``paginate`` raises
        `~jmapy.errors.JMAPYError`.

    ``Type.get(ids)``, with a list or any other reference
        If the server refused the call as ``requestTooLarge``, ``paginate``
        fetches the ids ``maxObjectsInGet`` at a time. Otherwise the first
        response is all there is.

**A server that reports state, for consistency.**
    Objects created or destroyed while a query is paged through move its
    results, so a page could skip some. Each ``/get`` reports the state of the
    type's objects, and ``paginate`` watches it. If it changes, ``paginate`` runs
    through the query again (ids only) and fetches what it missed, up to
    ``retries`` times (3 unless given), then raises
    `~jmapy.errors.JMAPYPaginationError`. A server that reports no state for a
    type can't show a change, so its pages are taken as they come.

Each object is yielded once, even if two pages contain it.

Server limits
-------------

Before sending a request, the session checks it against the server's
``maxCallsInRequest``, ``maxObjectsInSet`` (the ``create``, ``update`` and
``destroy`` entries of each ``/set``), ``maxSizeRequest`` and, for uploads of
bytes, ``maxSizeUpload``. A request over a limit raises
`~jmapy.errors.JMAPYLimitError`, which names the limit, the server's maximum and
the size of the request, and nothing is sent. jmapy doesn't split requests for
you: split them yourself, or use ``paginate`` for reads.

The session also obeys ``maxConcurrentRequests`` and ``maxConcurrentUpload``.
Extra requests wait their turn in order. Requests over HTTP and over the
WebSocket count together. Cancelling the task that awaits a request, as
``asyncio.timeout`` does, gives up its turn. If the session resource changes
these limits, the new ones apply at once, without waiting for the requests under
way. Leaving the session's block waits for the requests and uploads still under
way.

Capabilities and accounts
-------------------------

Every request lists the capabilities it uses in ``using``. jmapy works this list
out from the calls: the core capability, always, and the capability of each
call. If a call needs a capability the session wasn't started with, the request
raises `~jmapy.errors.JMAPYError`. If the server or the account lacks the
capability, it raises `~jmapy.errors.CapabilityNotSupportedError`. In both cases
nothing is sent. A server supports a capability by naming it among its own
capabilities or an account's; Stalwart names ``urn:stalwart:jmap`` only in its
accounts. To check beforehand, use ``session.supports(MailCapability)``, which
takes a capability class or a URN.

A call without ``account_id=`` goes to the server's primary account for the
call's capability. ``session.accounts`` lists every account the session resource
names, each with its name, whether it is personal or read-only, and its
capabilities.

A capability's settings from the session resource are typed:
``session.capability(MailCapability).settings`` for the server-wide ones, and
``.account_settings(account_id)`` for one account's.
``session.setting(urn, Model, account_id)`` reads a capability by its URN from
that account alone, so it also works for a capability that only the account
names.

When a response says the session resource has changed (``sessionState``), the
session fetches it again from where it first came from. Settings, accounts and
URLs then come from the new resource, ``overwrite_session`` still applies, new
limits on concurrent requests take effect, and push reconnects if its URLs
moved. If the fetch fails, the session logs a warning and keeps the resource it
has until the state changes again. ``await session.refetch()`` fetches it on
demand.
