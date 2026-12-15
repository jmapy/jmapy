Sharing (RFC 9670)
==================

The sharing extension lets users share data, such as calendars or address books,
with other people. It adds two data types:

- A `~jmapy.capability.principals.Principal` is someone or something data can be
  shared with: a person, a group, a resource such as a room, or a location.
- A `~jmapy.capability.principals.ShareNotification` records that your access to
  something shared changed.

Start the session with `~jmapy.capability.principals.PrincipalsCapability` to use
them.

Finding principals
------------------

.. code-block:: python

   from jmapy.capability.principals import Principal, PrincipalsCapability
   from jmapy.orm import and_

   async with start_session(login, MailCapability, PrincipalsCapability) as session:
       response = await session.execute(
           Principal.query(
               filter=and_(
                   Principal.type == "individual",
                   Principal.text_contains("jo")
               )
           )
           .then(
               lambda found: Principal.get(found.ids)
           )
       )
       people = [person async for person in response.paginate(Principal)]

``text_contains`` searches the name, email and description; ``name_contains``
and ``email_contains`` search one each. ``Principal.type`` and
``Principal.time_zone`` filter by equality, and ``Principal.has_account(...)``
finds the principals that own given accounts.

``Principal.set`` is the standard ``/set``. The server refuses what it doesn't
allow as ``forbidden``, which is often everything but the name, description and
time zone of your own principal. ``session.add_repo(Principal)`` keeps a copy of
the principals, as for any other type (see :doc:`repositories`).

Your own principal, and the owner of an account, come from the session resource:

.. code-block:: python

   from jmapy.capability.principals import PRINCIPALS_URN, PrincipalsAccountSettings

   settings = session.setting(PRINCIPALS_URN, PrincipalsAccountSettings, account_id)
   me = settings.current_user_principal_id

   owner = session.capability(PrincipalsCapability).owner(account_id)   # or None

Share notifications
-------------------

.. code-block:: python

   from jmapy.capability.principals import ShareNotification
   from jmapy.orm.filtering import Comparator

   response = await session.execute(
       ShareNotification.query(
           sort=[Comparator("created", is_ascending=False)]
       )
       .then(
           lambda found: ShareNotification.get(found.ids)
       )
   )
   notifications = response.expect_all()[1].list
   for notification in notifications:
       print(notification.changed_by.name, notification.name, notification.new_rights)

   # Dismissing destroys them; that's all a ShareNotification/set may do.
   await session.execute(
       ShareNotification.set(
           [n.id for n in notifications]
       )
   )

To find notifications, ``ShareNotification.after(moment)`` and
``before(moment)`` filter by when they were made, and
``ShareNotification.object_type`` and ``object_account_id`` filter by equality.

Sharing an object
-----------------

A type that can be shared has three properties (RFC 9670, section 4):
``is_subscribed``, ``my_rights`` and ``share_with``. ``share_with`` maps the id
of each principal the object is shared with to that principal's rights. A type
declares the three like any other property, with the rights its own
specification defines. Sharing is a patch of one entry, and
setting the entry to ``None`` revokes the share. ``Calendar`` here stands for any
shareable type:

.. code-block:: python

   await session.execute(
       Calendar.set(
           update={
               calendar_id: {
                   Calendar.share_with[principal_id]: {"mayRead": True}
               }
           }
       )
   )

Accounts the session doesn't list
---------------------------------

With sharing, the session resource lists only your own accounts and the shared
accounts you are subscribed to something in. The others you can reach appear in
each principal's ``accounts``, each with its name and capabilities, as
``session.accounts`` gives them. Requests, repositories and blob transfers accept
their ids like any other.

The session can't read the settings of such an account, so
``session.setting(urn, Model, account_id)`` raises for it. They are in the
account's ``account_capabilities``.

The server doesn't push changes for unlisted accounts, so a repository on one
asks the server for changes on every read (see :doc:`repositories`).

.. note::

   Servers may leave things out. Stalwart 0.16 sends no ``time_zone``,
   ``capabilities`` or ``accounts`` for principals, and names no account owners;
   jmapy reads those as None.
