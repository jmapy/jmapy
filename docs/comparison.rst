Comparison
==========

jmapy |release| against `jmaplib <https://pypi.org/project/jmaplib/>`_ 3.1.0
(import name ``jmap``) and `jmapc <https://pypi.org/project/jmapc/>`_ 0.4.1, as
of December 2026. The other two were read from their released source; "no" means
nothing was found there.

Packaging
---------

.. list-table::
   :header-rows: 1
   :widths: 22 26 26 26

   * -
     - jmapy
     - jmaplib
     - jmapc
   * - License
     - MIT
     - AGPL-3.0-only (MIT up to 2.1.0)
     - GPL-3.0-only
   * - Distribution
     - PyPI
     - PyPI
     - PyPI
   * - Python
     - ≥ 3.12
     - ≥ 3.11
     - 3.11 – 3.14
   * - I/O
     - asyncio only
     - Sync and async (anyio: asyncio or trio)
     - Sync only
   * - Models
     - pydantic; chains typed end to end
     - pydantic; strict argument checks
     - dataclasses-json

Requests
--------

.. list-table::
   :header-rows: 1
   :widths: 22 26 26 26

   * -
     - jmapy
     - jmaplib
     - jmapc
   * - Result references
     - ``.then(lambda r: ...)`` on typed attributes
     - Batch handles (``ref_ids()``, ``CreationRef``)
     - ``Ref("/ids")`` paths
   * - Discovery
     - SRV (DNSSEC-checked), then well-known
     - SRV (extra), well-known
     - Well-known only
   * - Session changes
     - Refetched automatically; push reconnects if URLs move
     - ``session_stale`` flag; app calls ``refresh_session()``
     - Cached session dropped, refetched on next use
   * - Auth
     - Basic, Bearer, OAuth 2.0/2.1 (PKCE, device, client credentials, refresh,
       dynamic registration); any aiohttp middleware
     - Basic, Bearer, callable, OAuth2 (PKCE, device, refresh, dynamic registration)
     - Basic, Bearer, any ``requests`` auth
   * - Server limits
     - Checks calls, ``/set`` size, request and upload size; **refuses**
       (``JMAPYLimitError``), doesn't split
     - **Splits** batches and ``/get`` to fit; refuses oversized ``/set``;
       checks upload size
     - No
   * - Concurrency limits
     - Enforced (requests and uploads)
     - Parsed, not enforced
     - No
   * - Retries
     - No automatic request retries
     - Automatic, for safe failures
     - No
   * - Paging
     - ``paginate()`` over a whole ``/get``, restarts if results change
     - ``QueryView`` (cached query window, ``/queryChanges``)
     - No
   * - ``createdIds`` across requests
     - Yes
     - Yes
     - Parsed, not sent

.. _comparison-caching:

Caching
-------

jmapy keeps the objects themselves and keeps them current. jmaplib computes what
changed and leaves storing objects to your application ("the library stays
stateless itself"). jmapc has no caching.

.. list-table::
   :header-rows: 1
   :widths: 22 26 26 26

   * -
     - jmapy
     - jmaplib
     - jmapc
   * - Local copy of objects
     - Yes: a repository per type and account
     - No: your application stores them
     - No
   * - Storage
     - Memory (bounded), Redis/Valkey, or your own ``Cache``
     - Your own; ships an in-memory ``StateStore`` for state strings only
     - None
   * - Kept current
     - Automatically: a push marks the copy stale, and the next read applies
       ``/changes``
     - Your application listens for pushes and runs ``ChangeStream``
     - No
   * - Reads without a request
     - Yes, while a push channel covers the type
     - Not applicable
     - No
   * - Follows ``hasMoreChanges``
     - Yes
     - Yes (``ChangeStream``)
     - No
   * - ``cannotCalculateChanges``
     - Reloads everything automatically
     - Raises ``ResyncRequiredError``; your application reloads
     - Not handled
   * - First load
     - Paged; starts over if objects change during it
     - Your application's job
     - No
   * - Across restarts
     - With Redis/Valkey, catches up from the stored state
     - If your application persists its ``StateStore``
     - No
   * - Your own writes
     - A ``/set`` response's new state marks the copy stale
     - Your application's job
     - No
   * - Lost data in the store
     - Detected (``is_dirty``); the copy isn't trusted until reloaded
     - Not applicable
     - No
   * - Concurrent reads
     - Share one catch-up
     - Not applicable
     - No
   * - Cached query results
     - No: repositories hold objects, not query results
     - Yes: ``QueryView`` keeps a sparse result list current with
       ``/queryChanges``
     - No
   * - With async code
     - Yes
     - ``ChangeStream`` takes the sync client only
     - No

Sync and push
-------------

.. list-table::
   :header-rows: 1
   :widths: 22 26 26 26

   * -
     - jmapy
     - jmaplib
     - jmapc
   * - Event source
     - Yes; reconnects, and notices a silently dropped connection by the
       server's pings
     - Yes; reconnects and resumes
     - Yes (generator)
   * - WebSocket (RFC 8887)
     - Used automatically for requests and push, HTTP fallback
     - Separate ``WebSocketClient`` (extra)
     - No
   * - Push subscriptions
     - Create, verify, auto-renew, decrypt (RFC 8291)
     - Helpers for create/verify/renew; decrypt (extra)
     - No
   * - VAPID (RFC 9749)
     - Key, rotation notifications, signature check
     - Key, rotation detection
     - No

Coverage
--------

.. list-table::
   :header-rows: 1
   :widths: 22 26 26 26

   * -
     - jmapy
     - jmaplib
     - jmapc
   * - Blob (RFC 9404)
     - Yes
     - Yes
     - No
   * - Sharing (RFC 9670)
     - Yes
     - Yes
     - No
   * - Mail (RFC 8621)
     - Add-ons ``jmapy-mail``, ``jmapy-submission``,
       ``jmapy-vacationresponse``, ``jmapy-mdn``; no S/MIME
     - Mail, submission, vacation, MDN, S/MIME
     - Email, Mailbox, Thread, SearchSnippet, Identity, EmailSubmission
   * - Other specs
     - Add-ons ``jmapy-quota``, ``jmapy-contacts``, ``jmapy-sieve``;
       Stalwart management (``jmapy-stalwart``)
     - Contacts, quotas, Sieve; calendars and files (experimental)
     - Fastmail MaskedEmail
   * - Your own types
     - Typed data types and capability classes
     - Raw ``client.call``
     - ``CustomMethod``

Tooling
-------

.. list-table::
   :header-rows: 1
   :widths: 22 26 26 26

   * -
     - jmapy
     - jmaplib
     - jmapc
   * - Test fake server
     - No (the test suite's isn't packaged)
     - ``jmap.testing.FakeJMAPServer``, conformance tool
     - No
   * - CLI
     - No
     - Yes (extra)
     - No

In short
--------

- **jmapy**: asyncio services that keep state in sync. Repositories that cache
  objects and keep them current, automatic WebSocket, and full push subscription
  and VAPID support. Async only, Python 3.12+. MIT.
- **jmaplib**: widest spec coverage, OAuth2, sync and async, CLI, test fake.
  AGPL.
- **jmapc**: small synchronous mail client. GPL.
