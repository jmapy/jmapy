# jmapy

An asyncio client for JMAP (RFC 8620). It is also:
 - Strictly typed. Your editor can infer what values are returned by your requests. This is because **jmapy** is:
 - SQLAlchemy-like. JMAP, despite the name, is not strictly a mail protocol. At its core, it is an object synchronization protocol. Therefore, jmapy attempts to replicate Python ORM libraries in its design.
 - Extremely modular. This package implements the core protocol, blob management and sharing. You will likely want to also install the `jmapy-mail` and `jmapy-submission` packages. All packages get installed under the `jmapy.capability` namespace.
 - WebSockets and all push notifications have built-in support. This package implements RFCs 8620, 8887, 9404, 9670 and 9749 for JMAP, and RFCs 8291, 8292 and 8188 for Web Push.
 - jmapy also has a client implementation of OAuth 2.0 and 2.1, commonly used by JMAP servers.
 - jmapy optionally has built-in caching. It can watch for state changes and update the cache for you. It has built-in support for storing the cache in memory or in a Redis-like server.

## Quick Example

```py
import asyncio

from jmapy.capability.mail import Email, MailCapability
from jmapy.oauth import OAuthClient, OAuthServer
from jmapy.orm.filtering import Comparator
from jmapy.session import start_session

DOMAIN = "mail.example.com"


async def main() -> None:
    server = await OAuthServer.discover(f"https://{DOMAIN}")
    assert server, "The server publishes no OAuth metadata"
    flow = await OAuthClient(server, "jmapy").device_code()
    print(f"Open {flow.verification_uri} and enter {flow.user_code}")
    login = await flow.login(domain=DOMAIN)  # waits until you approve in the browser

    async with start_session(login, MailCapability) as session:
        response = await session.execute(
            Email.query(
                sort=[Comparator(Email.received_at.attr_name, is_ascending=False)],
                limit=3,
            ).then(
                lambda query: Email.get(
                    query.ids, properties=[Email.subject, Email.preview]
                )
            )
        )
        _, emails = response.expect_all()
        for email in emails.list:
            print(email.subject, "-", email.preview)


asyncio.run(main())
```

First, `OAuthServer.discover` fetches the server's OAuth metadata. Then an `OAuthClient` requests a device code, which comes with a URL for the user to open and a code to enter there. `flow.login` waits for that to be completed.

When `start_session` is called, it uses the domain's SRV records to discover the JMAP endpoint, and falls back to the `/.well-known/jmap` URL. It uses the login from before to fetch the session information, and it maintains a connection with the server while the block runs.

Then a request is constructed. The `query` method of the data type `Email` finds the IDs, and `.then` chains another call onto it. You can pass in a callable, and what it reads from the earlier call becomes a reference that the server fills in, so both calls go out as one request. Then `session.execute` makes the request.

`response.expect_all` is similar to `.scalars` in SQLAlchemy. It returns the typed responses, or raises an error if a call failed. There are other methods to get typed responses too. Then the emails are displayed to the user.


## Installation

```sh
pip install jmapy
```

jmapy needs Python 3.12 or later. It is pure Python, so the same wheel installs
on every platform. Encrypted push subscriptions and VAPID checks need the
`crypto` extra: `pip install "jmapy[crypto]"`.

Other capabilities are packages of their own, each with its own repository and
documentation:

| Package | What it adds | Links |
| --- | --- | --- |
| `jmapy-mail` | JMAP Mail (RFC 8621) | [repository](https://github.com/jmapy/jmapy-mail), [docs](https://jmapy.github.io/jmapy-mail/) |
| `jmapy-submission` | JMAP Submission (RFC 8621), for sending mail | [repository](https://github.com/jmapy/jmapy-submission), [docs](https://jmapy.github.io/jmapy-submission/) |
| `jmapy-vacationresponse` | JMAP Vacation Response (RFC 8621), for automatic replies | [repository](https://github.com/jmapy/jmapy-vacationresponse), [docs](https://jmapy.github.io/jmapy-vacationresponse/) |
| `jmapy-mdn` | JMAP MDN (RFC 9007), for read receipts (beta) | [repository](https://github.com/jmapy/jmapy-mdn), [docs](https://jmapy.github.io/jmapy-mdn/) |
| `jmapy-quota` | JMAP Quotas (RFC 9425) (beta) | [repository](https://github.com/jmapy/jmapy-quota), [docs](https://jmapy.github.io/jmapy-quota/) |
| `jmapy-contacts` | JMAP Contacts (RFC 9610), for address books and contact cards (beta) | [repository](https://github.com/jmapy/jmapy-contacts), [docs](https://jmapy.github.io/jmapy-contacts/) |
| `jmapy-sieve` | JMAP Sieve Scripts (RFC 9661), for mail filters (beta) | [repository](https://github.com/jmapy/jmapy-sieve), [docs](https://jmapy.github.io/jmapy-sieve/) |
| `jmapy-stalwart` | Stalwart's management API | [repository](https://github.com/jmapy/jmapy-stalwart), [docs](https://jmapy.github.io/jmapy-stalwart/) |

The example above needs `jmapy-mail`.

## Documentation

The documentation is at <https://jmapy.github.io/jmapy/>.

## Helper Methods

`response.paginate(Type)` yields every object of a `/get`, based on criteria from
`/query`. It continues fetching the pages the server left out. Each
page says the state of the type's objects, so `paginate` notices if something changes
during pagination. If it needs to, it goes through the query again from its start, and
fetches only the objects it hasn't given yet. If the objects change during every
pass, it raises `JMAPYPaginationError` after `retries` passes. A server that gives no
state for a type, as Stalwart gives none for the objects that configure it, can't
show a change, so its pages are taken as they come.

More in the [requests guide](https://jmapy.github.io/jmapy/guide/requests.html).

## Repositories and caches

`await session.add_repo(Type)` keeps a copy of a type's objects, which `get(id)` and
`get_all()` read. It loads them once and then follows the server's changes. The
load pages through them as `paginate` does, with the repository's `retries` (3).

```python
mailboxes = await session.add_repo(Mailbox)  # loads every mailbox once

inbox = await mailboxes.get(inbox_id)  # read from the copy
for mailbox in await mailboxes.get_all():
    print(mailbox.name, mailbox.unread_emails)
```

While the server pushes changes, a read sends no request unless something changed.
The copy lives in memory unless you give `add_repo` another cache. A `KVCache`
keeps it in Redis or Valkey, so the next run starts from it:

```python
from redis.asyncio import Redis

from jmapy.cache import KVCache

mailboxes = await session.add_repo(
    Mailbox, cache=KVCache(Redis(), Mailbox, "myapp:me@example.com:Mailbox")
)
```

More in the [repositories guide](https://jmapy.github.io/jmapy/guide/repositories.html).

## State changes and the event source

The session's repositories hear about changes through the event source. A program
can hear them too, including for types it keeps no repository of, such as
`EmailDelivery`:

```python
async with session.state_changes("EmailDelivery", Mailbox) as changes:
    async for change in changes:  # a StateChange, narrowed to those types
        print(change.changed)
```

The [push guide](https://jmapy.github.io/jmapy/guide/push.html) covers the
WebSocket, push subscriptions and VAPID.

## License

jmapy is released under the
[MIT License](https://github.com/jmapy/jmapy/blob/main/LICENSE). Copyright
(c) 2026 Nathan Zilora.

## Contributing

Bug reports and pull requests are welcome: open an
[issue](https://github.com/jmapy/jmapy/issues) or a
[pull request](https://github.com/jmapy/jmapy/pulls) on GitHub. A pull
request needs CI to pass, which includes every test at 100% line and branch
coverage, so a change comes with tests for what it adds.

### Setting up

The easiest way is the Nix flake, which takes Python from nixpkgs at the
version in `.python-version` and builds every dependency from `uv.lock`.
With direnv, run `direnv allow` once; without it, use `nix develop`. The dev shell
provides Python, uv and nixfmt, runs `uv sync` if there is no `.venv` yet, and
points git at `.githooks`, whose pre-commit hook runs `nix fmt` and
`nix flake check` and stages the fixes.

```sh
nix flake check   # sandboxed: every test with 100% coverage, ruff, basedpyright, the docs
nix fmt           # ruff's safe fixes and formatting, nixfmt
nix build         # Python with the library installed, in ./result
nix build .#dist  # the wheel and sdist, in ./result
nix flake update  # upgrade the flake inputs; `uv sync --upgrade` for Python packages
```

Nix only sees files tracked by git, so `git add` new files before running these.

Without Nix, uv is enough: `uv sync` installs the dependencies from `uv.lock`.

```sh
uv run pytest --cov     # the tests, with the coverage report
uv run ruff check .     # lint, and `uv run ruff format .` to format
uv run basedpyright     # type-check
uv run --group docs sphinx-build -W docs docs/_build   # the docs
```

The tests never reach a real server. `tests/fakes.py` has an in-memory JMAP server
with a notes capability that the scenario tests run on 127.0.0.1, so jmapy's own
HTTP, basic auth, uploads, downloads and push stream run against it, plus fakes
for the seams a local server can't stand in for: DNS for the SRV lookup, the HTTPS
fetch of the session resource, and a scripted event source for push timing.
`uv run pytest` runs them without Nix inside the shell.

### CI and releases

GitHub Actions runs `.github/workflows/ci.yml` for every pull request and every
push. It runs Build (`build.yml`), which makes the sdist and the wheel, then
Test (`test.yml`), which runs ruff, basedpyright and every test at 100%
coverage, builds the docs, and installs the wheel on its own under each
supported Python to run the suite against it. jmapy is pure Python, so the one
wheel is for every platform. A push to `main` also deploys the docs to GitHub
Pages.

To release, bump `version` in `pyproject.toml`, merge it to `main`, and push a
tag of the same version, such as `1.0.1`, on that commit. CI then builds and
tests it again, checks that the tag is the version and is on `main`, and
publishes the sdist and the wheel to PyPI through trusted publishing.
