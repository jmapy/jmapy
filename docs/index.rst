jmapy
=====

An asyncio client for JMAP (RFC 8620). You describe a request as a chain of typed
method calls, jmapy sends the whole chain to the server in one round trip, and the
answers come back as typed Python objects your editor and type checker understand.

If you have used SQLAlchemy, most of jmapy will feel familiar. Data types are
declared as classes whose attributes double as query expressions
(``Email.subject == "Hi"``), filters combine with ``and_``, ``or_`` and ``not_``,
nothing is sent until you call ``session.execute()``, and repositories keep a local
copy of objects the way a session keeps its identity map, except that jmapy keeps
the copy current by listening to the server.

.. code-block:: python

   user_login = BasicLogin("me@example.com", "secret")

   async with start_session(user_login, MailCapability) as session:
       response = await session.execute(
           Email.query(
               filter=Email.text_contains("invoice"),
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

What it covers:

- **Core** (RFC 8620): requests, result references, upload/download, ``/changes``
  sync, event source, push subscriptions.
- **WebSocket** (RFC 8887), used automatically when the server offers it.
- **VAPID** (RFC 9749), **Blob management** (RFC 9404), **Sharing** (RFC 9670).
- **Repositories**: local copies of a type's objects, kept current by push, in
  memory or in Redis/Valkey.
- **OAuth 2.0 and 2.1** logins, which renew their own tokens.
- **Batteries Not Included**: Other capabilities install as add-on packages,
  listed under Capabilities below: mail, sending, vacation responses, read
  receipts, quotas, contacts, Sieve scripts and Stalwart management. Install
  only what you need.

Install
-------

.. code-block:: console

   $ pip install jmapy jmapy-mail
   $ pip install "jmapy[crypto]"   # only for encrypted push subscriptions and VAPID checks

``uv add`` takes the same names. Requires Python 3.12 or later.

.. toctree::
   :maxdepth: 2
   :caption: Guide

   guide/quickstart
   guide/oauth
   guide/requests
   guide/repositories
   guide/push
   guide/blobs
   guide/sharing
   guide/extending

.. toctree::
   :maxdepth: 1
   :caption: Reference

   comparison
   api/index

.. toctree::
   :caption: Capabilities

   jmapy-mail <https://jmapy.github.io/jmapy-mail/>
   jmapy-submission <https://jmapy.github.io/jmapy-submission/>
   jmapy-vacationresponse <https://jmapy.github.io/jmapy-vacationresponse/>
   jmapy-mdn <https://jmapy.github.io/jmapy-mdn/>
   jmapy-quota <https://jmapy.github.io/jmapy-quota/>
   jmapy-contacts <https://jmapy.github.io/jmapy-contacts/>
   jmapy-sieve <https://jmapy.github.io/jmapy-sieve/>
   jmapy-stalwart <https://jmapy.github.io/jmapy-stalwart/>
