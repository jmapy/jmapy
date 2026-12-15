OAuth
=====

``jmapy.oauth`` logs in with OAuth access tokens instead of a password. You get an
`~jmapy.oauth.OAuthLogin` and pass it to ``start_session`` like any other login.
It adds the access token to every request and gets a new one whenever the old one
runs out, so a session that runs for days never notices its tokens expiring.

The same code works with OAuth 2.0 (RFC 6749) and OAuth 2.1 servers. OAuth 2.1 is
OAuth 2.0 with the unsafe options removed, and jmapy keeps to what both allow: the
authorization code grant always uses PKCE, the implicit grant isn't offered, and
tokens only travel in the ``Authorization`` header. The one exception is the
password grant, which only OAuth 2.0 has. It is there for servers that still need
it.

The client
----------

Start with the authorization server and your client's registration with it:

.. code-block:: python

   from jmapy.oauth import OAuthClient, OAuthServer

   login_url = "https://login.example.com"
   server = await OAuthServer.discover(login_url) or OAuthServer(
       token_endpoint=f"{login_url}/token"
   )
   client = OAuthClient(server, "my-client-id", "my-client-secret")

``discover`` reads the metadata the server publishes (RFC 8414, or OpenID Connect
Discovery). It returns None for a server that publishes none, so that you can name
the endpoints yourself, as above.

Leave the secret out for a public client, such as a desktop or command-line app.
The secret is sent as HTTP Basic credentials. Pass ``secret_in_body=True`` for a
server that only accepts it in the request body.

If the server doesn't know your client yet, and lets clients register themselves
(RFC 7591), ``register`` does that and gives you the client:

.. code-block:: python

   client = await OAuthClient.register(
       server,
       {
           "client_name": "My mail tool",
           "redirect_uris": ["http://127.0.0.1/callback"],
           "token_endpoint_auth_method": "none",   # a public client, with no secret
           "grant_types": ["authorization_code", "refresh_token"],
           "scope": "mail",
       },
   )

The keys are the RFC's own names, which `~jmapy.oauth.ClientMetadata` lists. Every
call registers another client, so keep ``client.client_id``, and
``client.client_secret`` if the client has one, and build the client from them on
later runs. A server that doesn't let just anyone register expects
``initial_access_token=``, a token it gave you for registering.

Logging in
----------

Pick the grant that fits who is logging in. Each one gives you an ``OAuthLogin``.

A service, as itself (client credentials):

.. code-block:: python

   login = await client.client_credentials(scope="mail")

A user with a browser (authorization code):

.. code-block:: python

   flow = client.authorization_code("https://app.example.com/callback", scope="mail")
   # Send the user's browser to flow.url. When it comes back to your redirect
   # URI, pass on the whole URL it came back to.
   login = await flow.login(callback_url)

In a web app the callback usually arrives in another request than the one that
built the URL. Keep ``flow.state`` and ``flow.code_verifier`` in the user's
session, and make the flow again in the callback handler:

.. code-block:: python

   flow = client.authorization_code(
       "https://app.example.com/callback",
       state=saved_state,
       code_verifier=saved_verifier,
   )
   login = await flow.login(str(request.url))

A user without a browser on this machine (device code, RFC 8628):

.. code-block:: python

   flow = await client.device_code(scope="mail")
   print(f"Open {flow.verification_uri} and enter {flow.user_code}")
   login = await flow.login()   # waits until the user has finished

A user with their password (OAuth 2.0 only):

.. code-block:: python

   login = await client.password("me@example.com", "secret")

Then start the session as usual:

.. code-block:: python

   async with start_session(
       login,
       MailCapability,
       jmap_session_endpoint="https://mail.example.com/.well-known/jmap",
   ) as session:
       ...

A token has no email address to find the JMAP server by, so either pass
``jmap_session_endpoint`` as above, or give the login the domain to look up:
every way to log in takes ``domain="example.com"``.

A login the server or the user refuses raises `~jmapy.errors.JMAPYOAuthError`.
Its ``error`` is the OAuth error code, such as ``access_denied`` for a user who
said no.

Keeping a login between runs
----------------------------

A user's login comes with a refresh token, which gets new access tokens without
the user. To spare them the browser on every run, save the token and load it the
next time. Every way to log in takes ``on_token``, a function or coroutine
function that is called with each new token:

.. code-block:: python

   from pathlib import Path

   from jmapy.oauth import OAuthLogin, OAuthToken

   def save(token: OAuthToken) -> None:
       Path("token.json").write_text(token.model_dump_json())

   login = await flow.login(callback_url, on_token=save)

On the next run:

.. code-block:: python

   token = OAuthToken.model_validate_json(Path("token.json").read_text())
   login = OAuthLogin(client, token, on_token=save)

Save from ``on_token`` rather than once on exit. Many servers replace the refresh
token each time it is used, as OAuth 2.1 requires for public clients, and the old
one stops working. The saved token is a credential, so protect it like a password.

How tokens are renewed
----------------------

- A token that expires within ``leeway`` seconds (30 by default) is renewed before
  the request goes out.
- A token the server refuses anyway, with HTTP 401, is renewed and the request is
  sent once more. An upload from a stream is the exception, because a stream can't
  be sent twice: that refusal raises `~jmapy.errors.JMAPYAuthenticationError`.
- Renewal uses the refresh token. Client credentials and password logins ask the
  way they first did when they have no refresh token, or it stops working.
- Requests that find the token expired at the same moment share one renewal.
- When a login can't be renewed, because its refresh token expired or was revoked,
  the request raises `~jmapy.errors.JMAPYOAuthError` with the error
  ``invalid_grant``. Log the user in again.

The push connection logs in the same way. If a renewal fails while it reconnects,
it keeps trying, as it does when the server is unreachable.
