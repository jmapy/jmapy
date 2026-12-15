Quickstart
==========

This page opens a session, sends a first request, and walks through what jmapy
does with it. The examples use the mail types from ``jmapy-mail``; everything
works the same for any other capability.

Opening a session
-----------------

A session is your connection to one JMAP server as one user. Starting it fetches
the server's *session resource*: the JSON document that lists the capabilities
the server supports, the accounts the user can reach, and the URLs for API
calls, uploads, downloads and push.

.. code-block:: python

   import asyncio

   from jmapy.auth import BasicLogin
   from jmapy.capability.mail import Email, MailCapability
   from jmapy.session import start_session


   async def main() -> None:
       login = BasicLogin("me@example.com", "secret")
       async with start_session(login, MailCapability) as session:
           print(session.username, list(session.accounts))


   asyncio.run(main())

``start_session`` finds the server, fetches the session resource and starts the
background connections that deliver changes. As an ``async with`` block, the
session runs for the block and shuts down cleanly when it ends.

- Pass every capability you will call for the duration of the session. Core is always included.
- Without ``jmap_session_endpoint=``, the server is found through the
  ``_jmap._tcp`` SRV record of the login's domain. It must be DNSSEC-validated unless
  ``allow_insecure_srv_lookup=True``. If that fails, ``https://<domain>/.well-known/jmap`` will be tried.
- ``start_session(...)`` can also be awaited for a session you enter later.
- Leaving the block waits for requests in flight and closes push connections.

Other options you may want:

``timeout=``
    An ``aiohttp.ClientTimeout`` for every request. The default allows five minutes.
``accept_language=``
    Ask the server to write error descriptions in your users' language, such as
    ``"de, en;q=0.5"``.
``enable_sse=False``, ``enable_ws=False``
    Don't open the event source or the WebSocket (see :doc:`push`).
``overwrite_session=``
    Replace values in the server's session resource, such as a URL the server
    gives wrongly behind a proxy.
``connector=``
    An aiohttp connector of your own, for TLS or connection-pool settings.

Authentication
--------------

``BasicLogin`` sends HTTP Basic credentials. For OAuth access tokens, which
jmapy renews as they expire, see :doc:`oauth`. For any other scheme, subclass
`~jmapy.auth.AccountAuthProtocol`. It has two parts: an aiohttp middleware that
adds credentials to each request, and a ``domain`` that discovery looks the server
up by. The domain may be None if you always pass ``jmap_session_endpoint``.

.. code-block:: python

   from typing import override

   from aiohttp import ClientHandlerType, ClientRequest, ClientResponse

   from jmapy.auth import AccountAuthProtocol


   class TokenLogin(AccountAuthProtocol):
       def __init__(self, domain: str, token: str) -> None:
           self._domain = domain
           self.token = token

       @override
       async def middleware(
           self, request: ClientRequest, handler: ClientHandlerType
       ) -> ClientResponse:
           request.headers["Authorization"] = f"Bearer {self.token}"
           return await handler(request)

       @property
       @override
       def domain(self) -> str:
           return self._domain

A first request
---------------

.. code-block:: python

   from jmapy.orm.filtering import Comparator

   response = await session.execute(
       Email.query(
           filter=Email.text_contains("invoice"),
           sort=[Comparator(Email.received_at.attr_name, is_ascending=False)],
           limit=20
       )
       .then(
           lambda found: Email.get(
               found.ids,
               properties=[Email.subject, Email.from_]
           )
       )
   )
   query, emails = response.expect_all()
   for email in emails.list:
       print(email.subject)

This finds the 20 newest emails mentioning "invoice" and fetches their subject and
sender. It takes one round trip, although the second call needs the result of the
first.

What ``.then`` does
~~~~~~~~~~~~~~~~~~~

1. **Nothing is sent yet.** ``Email.query(...)`` returns a
   `~jmapy.orm.base.MethodChain`, a description of one call. The call has a method
   name (``Email/query``), its arguments converted to JMAP's camelCase JSON, a
   random call id, and the class its response will be read into
   (``QueryResponse``).

2. **Your lambda runs immediately**, while the chain is built, not when the
   response arrives. Its argument ``found`` is not a response. It is the class
   ``QueryResponse``, bound to the query's call id. Reading an attribute of it
   gives a *result reference*: ``found.ids`` means "the ``ids`` of the result of
   the query call", not a list of ids.

3. **A reference is sent as a ``#`` argument.** When ``Email.get`` receives a
   reference instead of a list, it sends it under ``#ids``. The request body is:

   .. code-block:: json

      [
        ["Email/query", {
          "accountId": "u1",
          "filter": {"text": "invoice"},
          "sort": [{"property": "receivedAt", "isAscending": false}],
          "limit": 20
        }, "c0"],
        ["Email/get", {
          "accountId": "u1",
          "#ids": {"resultOf": "c0", "name": "Email/query", "path": "/ids"},
          "properties": ["subject", "from"]
        }, "c1"]
      ]

   The server runs the query, takes ``/ids`` from its result and runs the get
   with them (RFC 8620, section 3.7). If the query fails, the server fails the
   get too, with ``invalidResultReference``.

4. **``execute`` checks before it sends.** It fills in each call's account (the
   primary account for the call's capability, unless you pass ``account_id=``),
   lists the capabilities the request uses in ``using``, and checks the request
   against the server's limits. A request the server would refuse raises an error
   instead of being sent. The request then goes over the WebSocket if one is open,
   and as an HTTP POST otherwise.

5. **Responses are matched by call id and typed.** Each response is validated
   into the class recorded in step 1. The chain's type is
   ``MethodChain[QueryResponse, GetResponse[Email]]``, so ``expect_all()``
   returns ``tuple[QueryResponse, GetResponse[Email]]``, and a type checker knows
   that ``emails.list`` is a ``list[Email]``.

6. **The session takes note.** New states in the response tell your
   repositories that something changed (see :doc:`repositories`). A changed
   ``sessionState`` makes the session fetch the session resource again.

A reference can point deeper into a result. ``got.list.all.thread_id`` is
``/list/*/threadId``, the thread id of every object of a ``/get``. To add a call
that doesn't use the previous result, pass a chain instead of a lambda:
``Email.query(...).then(Mailbox.get())``.

Coming from SQLAlchemy
----------------------

The ideas map closely:

.. list-table::
   :header-rows: 1

   * - SQLAlchemy
     - jmapy
   * - Mapped class, ``class User(Base)``
     - Data type, ``class Email(DataType)``
   * - ``mapped_column(...)``
     - ``Reference(...)``, ``ListReference(...)``, ``DictReference(...)``
   * - ``User.name == "x"``, ``and_``, ``or_``, ``not_``
     - ``Email.subject == "x"``, ``and_``, ``or_``, ``not_``
   * - ``select(User).where(...).order_by(...)``
     - ``Email.query(filter=..., sort=[...])``
   * - A subquery
     - A result reference, ``.then(lambda found: ...)``
   * - ``session.execute(statement)``
     - ``await session.execute(chain)``
   * - ``result.scalars().all()``
     - ``response.expect_first().list``
   * - ``yield_per``
     - ``response.paginate(Email)``
   * - ``update(User).values(...)``
     - ``Email.set(update={email_id: {Email.subject: "..."}})``
   * - The identity map
     - A repository, kept current by the server's push

Three differences matter:

- A ``/query`` returns ids, not objects. Fetching objects is a ``/get``, usually
  chained with ``.then``.
- Objects are plain values. Changing an attribute writes nothing back; send a
  ``/set`` to change the server.
- There is no lazy loading. A property you didn't ask for in ``properties=`` is
  missing, and reading it raises ``TypeError``. ``obj.value_of(Type.prop)`` returns
  None instead.

Next, :doc:`requests` covers filters, writes, errors and paging in detail.
