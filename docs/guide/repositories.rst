Repositories and caches
=======================

Many programs read the same objects again and again: the list of mailboxes, the
user's identities, a server's configuration. A *repository* keeps a local copy of
one type's objects in one account and keeps it current, so those reads cost no
round trip. It plays the part of SQLAlchemy's identity map, except that the server
tells jmapy when the copy goes stale.

.. code-block:: python

   mailboxes = await session.add_repo(Mailbox)   # the primary account's mailboxes

   inbox = await mailboxes.get(inbox_id)
   everything = await mailboxes.get_all()
   unread = [box for box in everything if box.unread_threads]

   session.repository(Mailbox) is mailboxes      # find it again later

There is one repository per type and account. ``add_repo`` raises ``ValueError``
for a second one, and the session keeps it only as long as you hold a reference.
The type must be a `~jmapy.cache.CachableDataType`, which means it has an ``id``
and supports ``/get`` and ``/changes``.

How a read works
----------------

1. **The first read loads everything.** It fetches every object a page at a
   time, as ``paginate`` does (see :doc:`requests`), so objects that change
   during the load aren't missed. ``repository.retries`` (3) sets how often it
   starts over before giving up.
2. **Later reads come from the cache** while nothing has changed. While a push
   channel covers the type (the event source, the WebSocket or a verified push
   subscription, see :doc:`push`), the repository waits for the server to say
   the type changed, and reads send no request at all.
3. **After a change, the next read catches up.** It sends one request with a
   ``/changes`` call and ``/get`` calls for what was created and updated, and
   repeats it while the server has more changes. If the server can't say what
   changed (``cannotCalculateChanges``), it loads everything again.

Several tasks reading at once share one catch-up. Your own writes count as
changes too: the new state in a ``/set`` response marks the repository stale, so
your next read includes what you just changed. ``await repository.refresh()``
catches up even when nothing said it should.

Without a push channel, the repository can't know when the server changed, so
every read sends a ``/changes`` call first. That is still cheaper than fetching
the objects, but not free.

.. note::

   With the sharing extension (RFC 9670), the server doesn't push changes for
   accounts the session resource doesn't list, so a repository on one of those
   catches up on every read. When the session resource comes to list the
   account, the next read catches up once more, and the repository relies on
   pushes from then. In a listed shared account, the server may also leave out
   changes to records you aren't subscribed to (RFC 9670, section 1.4); call
   ``refresh()`` when that matters.

A repository has no query language. Filter ``get_all()`` in Python, as above,
or send a ``/query`` to the server when the set is too large to keep locally.

Caches
------

The repository keeps its copy in a cache. The default,
`~jmapy.cache.MemoryCache`, holds up to 10,000 objects (``max_items``) and raises
`~jmapy.errors.JMAPYCacheFullError` past that.

`~jmapy.cache.KVCache` keeps the copy in Redis or Valkey. The objects outlive your
process, so the next run catches up from the stored state with ``/changes``
instead of loading everything again:

.. code-block:: python

   from redis.asyncio import Redis

   from jmapy.cache import KVCache

   redis = Redis()
   mailboxes = await session.add_repo(
       Mailbox,
       cache=KVCache(redis, Mailbox, f"myapp:{account_id}:Mailbox")
   )

The prefix must be unique per server, account and type. Objects and their state
live in one hash, ``{prefix}:objects``, so the store can't evict one without the
other.

To store the copy anywhere else, implement the `~jmapy.cache.Cache` protocol. Its
``is_dirty`` property must say when objects may be missing: before the first full
load, and after the store lost data. A repository doesn't trust a dirty cache:
``get`` asks the server for an object the cache lacks, and ``get_all`` loads
everything again.

See :ref:`comparison-caching` for how this compares with other JMAP libraries.
