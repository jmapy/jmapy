Blobs
=====

JMAP keeps binary data, such as attachments and raw messages, out of its JSON.
Each piece of binary data is a *blob*, stored on the server under a blob id, and
objects refer to it by that id (``Email.blob_id``, for instance). Blobs travel over
their own HTTP endpoints, which the session resource names.

Upload and download
-------------------

.. code-block:: python

   uploaded = await session.upload(
       b"hello",
       account_id,
       content_type="text/plain"
   )
   print(uploaded.blob_id, uploaded.size, uploaded.type)

``content_type`` defaults to ``application/octet-stream``. ``upload`` takes
bytes, or anything with ``async def read(size) -> bytes`` to stream a large file
without holding it in memory:

.. code-block:: python

   async with aiofiles.open("report.pdf", "rb") as file:
       await session.upload(file, account_id, content_type="application/pdf")

``download`` yields the blob in chunks. Pass a blob id, or any object with a
``blob_id``, such as an ``Email``. ``name`` and ``content_type`` set the file name
and type the server sends it with. jmapy percent-encodes them into the URL, so a
name may contain spaces or slashes.

.. code-block:: python

   async for chunk in session.download(email, account_id, name="message.eml"):
       ...

An upload of bytes over the server's ``maxSizeUpload`` raises
`~jmapy.errors.JMAPYLimitError` without sending anything. jmapy can't know a
stream's size in advance, so for streams the server checks.

``Blob.copy(from_account, to_account, blob_ids)`` copies blobs between accounts
and answers with a ``BlobCopyResponse``. It belongs to the core protocol and
needs no extra capability.

Blob management (RFC 9404)
--------------------------

The blob management extension adds three methods: ``Blob/upload`` builds blobs
inside an API request, ``Blob/get`` reads them (or part of them) as JSON, and
``Blob/lookup`` finds the objects that refer to a blob. Start the session with
`~jmapy.capability.blob.BlobCapability` to use them:

.. code-block:: python

   from jmapy.capability.blob import Blob, BlobCapability, DataSource, UploadObject

   async with start_session(login, MailCapability, BlobCapability) as session:
       response = await session.execute(
           Blob.upload(
               {
                   "greeting": UploadObject(
                       data=[DataSource.from_text("Hello, ")],
                       type="text/plain"
                   ),
                   "both": UploadObject(
                       data=[
                           DataSource.from_blob("#greeting"),
                           DataSource.from_bytes(b"world")
                       ]
                   )
               }
           )
           .then(
               Blob.get(
                   ["#both"],
                   digests=["sha-256"]
               )
           )
       )
       uploaded, got = response.expect_all()
       [blob] = got.list
       print(blob.content(), blob.size, blob.digest("sha-256"))

       found = await session.execute(
           Blob.lookup(
               [blob.id],
               [Email, Mailbox]
           )
       )
       print(found.expect_first().list[0].matched_ids)   # {"Email": [...], "Mailbox": [...]}

``Blob/upload`` builds each blob from parts: text, bytes, or a range of another
blob (``DataSource.from_blob(blob_id, offset, length)``). ``"#greeting"`` refers
to a blob created earlier in the same request. It saves a round trip for small
blobs; RFC 9404 recommends ``session.upload`` for anything over a megabyte.

``Blob/get`` returns ``data`` and ``size``, unless you ask for other
``properties``. The data comes as text if the bytes are UTF-8 and as base64
otherwise; ``blob.content()`` gives the bytes either way. ``offset`` and
``length`` read a range of each blob, and ``is_truncated`` says when a range ran
past the end. ``digests=`` asks for hashes in the algorithms the account lists
in ``supportedDigestAlgorithms``, which ``blob.digest(algorithm)`` reads.

``Blob/lookup`` looks in the types you name. The request uses those types'
capabilities too, so the session must have been started with them. A type the
server can't look in fails the call with ``unknownDataType``.

The session checks the extension's calls before sending them:

- A server or account without the extension raises
  `~jmapy.errors.CapabilityNotSupportedError`.
- A ``Blob/upload`` of a blob with more parts than the account's
  ``maxDataSources``, or more bytes than its ``maxSizeBlobSet``, raises
  `~jmapy.errors.JMAPYLimitError`.

Two checks are left to the server: the size of a blob that includes a range
running to the end of another blob, which the session can't count, and the
limits of an account given by reference.
