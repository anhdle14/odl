# odl - O'Reilly Downloader

A minimal, functional clone of [kirinnee/oreilly-downloader](https://github.com/kirinnee/oreilly-downloader).
Its headline feature is **fully automated cookie capture** via a Playwright browser session, so you never hand-extract cookies from DevTools again.

A Playwright session can read `HttpOnly` cookies through `context.cookies()`.
Those are the session cookies (`groot_sessionid`, `sessionid`, `csrftoken`) that the browser-console `document.cookie` trick can never see - and the ones O'Reilly's metadata API actually requires.

The download engine is [safaribooks](https://github.com/lorenzodifuccia/safaribooks), pinned to a fork that targets O'Reilly's current `/api/v2/epubs/` API.
The original tool calls the retired `/api/v1/book/` endpoint and fails with a `JSONDecodeError` on "Retrieving book info...".

## Requirements

- Docker (runs the download engine in an isolated image)
- Python 3.10+ (runs the CLI and the Playwright cookie capture)
- An O'Reilly Learning subscription that includes the book you want

## Install

```sh
cd ~/Developer/github.com/anhdle14/odl
python3 -m venv .venv && source .venv/bin/activate
pip install -e .
playwright install chromium
```

## Usage

### 1. Capture cookies (automated)

```sh
odl auth
```

A browser window opens.
Log in to O'Reilly however you normally do - username/password, SSO, your company portal, 2FA, all of it works because you drive the login yourself.
As soon as an authenticated session is detected, the cookies are harvested and written to `cookie.json`, and the browser closes.

By default a persistent profile is kept in `.odl-profile/`, so the next `odl auth` usually skips straight past login.
Use `--no-profile` for a throwaway session.

### 2. Download a book

Find the book on O'Reilly Learning and copy the id from its URL:

```
https://learning.oreilly.com/library/view/<slug>/<book_id>/
                                                  ^^^^^^^^^ this number
```

Then:

```sh
odl download <book_id>
```

This builds the Docker image on first run, downloads the book, and writes `<book_id>.epub`.
Pick a friendlier name with `-o`:

```sh
odl download 9780133456318 -o "Options, Futures, and Other Derivatives.epub"
```

The output is buffered, so expect a long quiet stretch before the file finishes.

### Automatic cookie refresh

The `orm-jwt` token O'Reilly issues is short-lived (~10 minutes), so a cookie captured earlier is usually stale by the time you download.
`odl download` handles this for you.

Before each download it checks the `orm-jwt` expiry.
If the token is expired or within `--skew` seconds of expiring (default 120), it silently re-mints a fresh one by loading O'Reilly headlessly with the saved `.odl-profile/` session - no window, no typing.
Only if that saved session has itself expired does it fall back to opening a browser for a full login.

This is why `odl auth` keeps a persistent profile by default: it is what makes the silent refresh possible.

#### Mid-download refresh

Large books can take longer to crawl than one ~10-minute token lifetime.
To handle that, `odl download` keeps cookies fresh *during* the download, not just at the start.

The book is downloaded with a bind-mounted cookie file instead of a one-shot copy.
A background thread watches the `orm-jwt` expiry and, shortly before it lapses, silently re-mints cookies from the saved profile and atomically replaces the mounted file.
The download engine (safaribooks, patched at build time) reloads the file on its next request whenever its modification time changes, so it stays authenticated without interruption.

This is on by default whenever a persistent profile exists.
It requires no browser window - the refresh is headless.

Flags:

| Flag                | Effect                                                                 |
| ------------------- | ---------------------------------------------------------------------- |
| `--skew N`          | Refresh if the token expires within `N` seconds (default: 120)         |
| `--no-live`         | Disable mid-download refresh; pass cookies once via stdin              |
| `--no-refresh`      | Skip the freshness check entirely and use `cookie.json` as-is          |
| `--non-interactive` | Never open a browser; fail if the silent refresh cannot renew cookies (useful in CI/cron) |

> Note: if the saved session itself fully expires (not just the short-lived token), the silent refresh can no longer renew it and the download will eventually stop.
> Run `odl auth` to log in again.

## How it fits together

```
odl auth          ->  Playwright (host)  ->  cookie.json   (flat {name: value})
odl download <id> ->  cookie.json | docker run -i odl/safaribooks:v2 sso <id>  ->  <id>.epub
```

| Component        | Role                                                              |
| ---------------- | ----------------------------------------------------------------- |
| `src/odl/auth.py`| Launches the browser, waits for login, dumps cookies              |
| `src/odl/cli.py` | `auth` / `download` subcommands, builds the image on demand       |
| `Dockerfile`     | Pins safaribooks to the `migrate-to-api-v2` fork                  |
| `docker/patch_safaribooks.py` | Build-time patch: cookie hot-reload + `ODL_COOKIE_FILE`  |
| `docker/sso`     | Reads cookies (mounted file or stdin), streams the `.epub` to stdout |
| `docker/login`   | Username/password variant (`email:password`)                      |

## Security

`cookie.json` and `.odl-profile/` hold live session credentials and are git-ignored.
Never commit them, and treat them like a password.

## Credits

- [lorenzodifuccia/safaribooks](https://github.com/lorenzodifuccia/safaribooks) - the download engine
- [sohailnajar/safaribooks `migrate-to-api-v2`](https://github.com/lorenzodifuccia/safaribooks/pull/377) - the v2 API fork
- [kirinnee/oreilly-downloader](https://github.com/kirinnee/oreilly-downloader) - the Docker wrapper this clones
