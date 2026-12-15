Push: state changes, WebSocket, subscriptions
=============================================

A JMAP server tells clients when data changes. It doesn't send the changed objects,
only a new *state* string for each type that changed, and the client fetches what
it needs. jmapy keeps one push channel open while the session runs and passes
every change to your repositories.

.. tip::

   **Let repositories do the listening when you can.** A repository already hears
   every change to its type and fetches it when you next read (see
   :doc:`repositories`). Listening yourself is for reacting to a change as it
   happens, such as notifying a user of new mail, or for types you don't keep a
   copy of.

Listening for changes
---------------------

.. code-block:: python

   async with session.state_changes(Mailbox, "EmailDelivery") as changes:
       async for change in changes:
           print(change.changed)   # {account_id: {"Mailbox": "new state"}}

``state_changes`` takes data types or type names, or nothing for every type. Each
change is a ``StateChange`` that lists, per account, the types that changed and
their new states. Your repositories have taken note of a change before you see
it, so reading one afterwards gets the new data. Iteration stops when the block
ends or the session stops.

``EmailDelivery`` is a pseudo-type that changes when new mail arrives, which makes
it the usual way to wait for mail. To have the session listen for types without a
block, call ``await session.core.listen_for(...)``.

The session listens for the types of its repositories, of open ``state_changes``
blocks and of ``listen_for``, and reconnects the event source when that set
changes. ``listen_for`` replaces only the types it was given the last time; the
repositories' types stay.

How changes arrive
------------------

jmapy picks the transport. You normally don't need to configure anything.

The WebSocket (RFC 8887)
~~~~~~~~~~~~~~~~~~~~~~~~

If the server offers a WebSocket, the session keeps one open. Requests then go
over it instead of HTTP, and if the server supports push over it
(``supportsPush``), changes arrive on it too and the event source stays closed. A
request never waits for the WebSocket: before it connects, and while it
reconnects, requests go over HTTP. The server answers each request as soon as it
is done, so a slow request doesn't hold up the ones after it.

If the connection fails or drops, the session reconnects with backoff
(``session.core.push_retry_delay``, doubling up to ``push_retry_maximum``), and
the event source delivers changes meanwhile, closing again once the WebSocket is
back. On reconnecting, the session tells the server the last state it heard, so
changes made while it was disconnected aren't lost.

A request whose connection drops before the server answers raises
`~jmapy.errors.JMAPYConnectionError`, which is also aiohttp's
``ClientConnectionError``, so one ``except`` catches a lost connection over HTTP
too. It is **not** sent again, because the server may already have carried it
out. A request that can't be sent on the WebSocket at all goes over HTTP instead.
As over HTTP, a request waits no longer than the session's ``timeout``, then
raises ``TimeoutError``.

``session.core.websocket.connected`` and ``.pushing`` report its status. Start the
session with ``enable_ws=False`` to use HTTP only; ``session.core.enable_ws``
takes effect the next time the session is entered.

Only the handshake has headers, so a connection keeps the credentials and
``Accept-Language`` it was made with:

- When the WebSocket URL or ``session.accept_language`` changes, the session lets
  the requests under way finish and then connects again. Requests go over HTTP
  meanwhile.
- A server closes the connection when its credentials expire. The next one is
  made with the login's current credentials.
- aiohttp middlewares of your own run on the handshake, not on each request sent
  over the WebSocket.

A server that won't speak JMAP over its WebSocket (it refuses the ``jmap``
subprotocol) isn't asked again until its session resource changes.

To use another URL than the server gives, overwrite only that capability. The
others stay as the server gives them:

.. code-block:: python

   from jmapy.capability.core.websocket import WEBSOCKET_URN

   start_session(
       login,
       overwrite_session={
           "capabilities": {
               WEBSOCKET_URN: {"url": "wss://jmap.example.com/ws", "supportsPush": True}
           }
       },
   )

.. note::

   A server may refuse something without saying what it refuses. Stalwart does
   in two cases:

   - A request it can't read: its ``RequestError`` has no ``requestId``. Over the
     WebSocket such a request fails only when the timeout runs out, where over
     HTTP it would fail at once.
   - A push of its own types, such as ``x:Domain``. The session can't tell that
     from a refused request, so after any refusal that names no request, the
     event source takes over the pushes until the WebSocket connects again.

The event source
~~~~~~~~~~~~~~~~

The event source is a long-lived HTTP response (server-sent events) that the
server writes changes to. The session uses it when there is no WebSocket push.
Disable it with ``enable_sse=False``.

A connection can die without closing, for example when a NAT drops it, and then
no more changes arrive. To notice, the session asks the server to send a ping
every ``session.core.push_ping`` seconds (15; 0 for no pings) while it has
nothing else to send. If nothing at all arrives for twice the server's ping
interval, the session treats the connection as dead and reconnects, and
repositories catch up on their next read. Until the server's first ping tells
its interval, the session waits twice the larger of ``push_ping`` and 30 seconds,
the slowest first ping the RFC allows.

Behind a proxy that buffers long responses, events arrive late or not at all.
Set ``session.core.push_close_after_state = True`` before the session connects:
the server then ends the response after each change (``closeafter=state``), and
the session reconnects at once. If the server instead closes within a second of
connecting every time, the session waits between reconnects as it does after a
failure.

Push subscriptions
------------------

A push subscription makes the server POST changes to an HTTPS endpoint of yours
(RFC 8620, section 7.2). Use one when your program can't hold a connection open,
such as a serverless function or a mobile backend. Encrypted pushes (RFC 8291)
need the ``crypto`` extra: ``jmapy[crypto]``. A subscription without keys gets
plain JSON and doesn't need it.

.. code-block:: python

   from jmapy.capability.core.push import PushKeys, PushSubscription, make_device_id

   keys = PushKeys.generate()   # store keys.private_key and keys.auth; both are secret

   response = await session.execute(
       PushSubscription.set(
           create={
               "push": PushSubscription(
                   device_client_id=make_device_id("app.example.com"),
                   url="https://app.example.com/jmap/push",
                   keys=keys.encryption_keys,
                   types=["Email", "Mailbox"]
               )
           }
       )
   )
   subscription = response.expect_first().created["push"]

   # In your web handler, for every POST to that URL:
   await session.receive_push(await request.read(), keys)

Pass every body POSTed to the URL to ``session.receive_push``:

- The first POST is a verification code. ``receive_push`` sends it back to the
  server, which then starts pushing.
- Each later POST is a ``StateChange``, which reaches your repositories and
  ``state_changes`` listeners like one from the event source.

Once verified, the subscription counts as a push channel: repositories trust it
and stop asking the server on every read. To rely on it alone, start the session
with ``enable_sse=False`` and ``enable_ws=False``.

- The repositories catch up once when the subscription starts covering their
  type, since changes made before then weren't pushed.
- The trust lasts until the subscription expires, or until you destroy it or
  drop the type, through ``session.execute``.
- A push that never reaches ``receive_push`` goes unnoticed, as a dropped POST
  would.

Subscriptions last across runs. After a restart, call
``await session.use_push_subscription(subscription_id)`` to count on one again. It
returns False if the server no longer has it or never verified it.

Expiry and renewal
~~~~~~~~~~~~~~~~~~

The session renews each subscription it counts on halfway to its expiry, asking
the server to keep it ``session.core.push_renew_for`` seconds from then (a week).
The server may cap that.

- A renewal that fails is tried again later.
- If the server refuses a renewal, or won't keep the subscription any longer, the
  session logs a warning and leaves it to expire. Make another before then.
- The session stops counting on a subscription a minute before it expires
  (``session.core.push_expiry_margin``, in seconds), to allow for the server's
  clock.

To manage expiry yourself, set ``session.core.renew_push_subscriptions = False``
and update the subscription with ``PushSubscription.set(update={subscription_id:
{PushSubscription.expires: ...}})``. With renewal on, a subscription you gave a
short expiry on purpose is renewed too.

A subscription's URL and keys can't change: destroy it and create another.

VAPID (RFC 9749)
----------------

Some push services, such as browsers' Web Push and UnifiedPush, accept only pushes
signed with a key you gave them when they issued the URL (RFC 8292). A server
that signs its pushes publishes its key in the session resource.
``session.vapid_key`` holds it, uncompressed and in base64url, the form push
services and the browser Push API take, or None if the server doesn't sign. Pass
it to the push service when you ask it for a URL, and make the subscription to
that URL.

When the server changes its key, subscriptions made under the old one must be
made again. The server destroys them once its transition period ends, and a push
service bound to the old key refuses pushes signed with the new one. The session
notices when it next fetches the session resource, or when the key changed just
as a subscription was made. It then stops relying on those subscriptions, logs a
warning and tells you:

.. code-block:: python

   async with session.push_key_changes() as changes:
       async for change in changes:
           url = await push_service.new_url(application_server_key=change.key)
           await session.execute(
               PushSubscription.set(
                   create={
                       "push": PushSubscription(
                           device_client_id=device_id,
                           url=url
                       )
                   },
                   destroy=list(change.subscriptions)
               )
           )

A change names only the subscriptions this session made or adopted with
``use_push_subscription``. Its ``old_key`` is the key they were made under.

If the subscription URL is your own endpoint, nothing checks the server's
signature for you. Check it before passing the body on (this also needs
``jmapy[crypto]``):

.. code-block:: python

   from jmapy.capability.core.push import verify_vapid

   verify_vapid(
       request.headers.get("Authorization", ""),
       session.vapid_key,
       endpoint_url
   )

``verify_vapid`` raises `~jmapy.errors.JMAPYPushError` if the push isn't signed by
that key for that URL's origin, in a token that expires within 24 hours. It
allows ``leeway`` seconds (60) for clock differences, and returns the key that
signed the push.

- While the server is changing keys, it may still sign pushes to older
  subscriptions with the old key. Pass both, ``[change.key, change.old_key]``,
  until those have been made again.
- A key of ``None``, which ``session.vapid_key`` is when the server signs
  nothing, counts as no key, so a push checked against it is refused.
- Pushes encrypted with keys are already authenticated by their secret. The
  signature matters most for pushes without keys.
