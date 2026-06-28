"""Build-time patch: teach safaribooks to survive O'Reilly's Akamai front.

Applied inside the Docker image after cloning the fork. Two surgical, anchored
edits (the build fails loudly if an anchor ever moves upstream):

  1. ``COOKIES_FILE`` honours the ``ODL_COOKIE_FILE`` env var, so we can point
     safaribooks at a bind-mounted file the host keeps fresh.
  2. ``requests_provider`` is hardened in two ways:
       a. It reloads the cookie file into the session jar whenever the file's
          mtime changes - so a long crawl picks up a refreshed ``orm-jwt``
          mid-download instead of dying when the token expires.
       b. It retries transient ``403``/``429`` responses (and connection
          errors) with exponential backoff. O'Reilly sits behind Akamai Bot
          Manager, which intermittently returns ``403 Access Denied`` even with
          valid cookies; the unpatched engine treats any non-200 as fatal and
          aborts the whole book on the first blip. The retry wrapper lets the
          crawl ride through these instead.
  3. The per-chapter ``filename`` is flattened to its basename. The v2 API
     encodes the path separator into the chapter id (``xhtml%2ffile.html``),
     which the engine writes verbatim as the on-disk filename AND as the OPF
     ``href``/``idref``. EPUB readers percent-decode the href back to
     ``xhtml/file.html`` and look in a nonexistent subfolder, so every page
     renders blank. Decoding + taking the basename makes the on-disk name, the
     OPF references, the NCX, and the engine's basename cross-links all agree.
  4. The EPUB is repackaged as a spec-compliant OCF container. The engine uses
     ``shutil.make_archive``, which neither places ``mimetype`` first nor stores
     it uncompressed; strict readers (notably Apple Books) can reject that.

safaribooks authenticates purely via the session cookie jar (no Bearer header),
so updating the jar is all that is needed to stay authenticated.
"""

import sys
from pathlib import Path

# The v2 API hands chapter ids with the path separator percent-encoded
# (xhtml%2ffile.html). The engine uses that string both as the on-disk filename
# and as the OPF href/idref; readers decode %2f -> / and fail to find the file,
# producing blank pages. Flatten to the unencoded basename at the single point
# where the filename is derived so every downstream reference stays consistent.
ANCHOR_IMPORT = "from urllib.parse import urljoin, urlparse, parse_qs, quote_plus"
REPLACE_IMPORT = ANCHOR_IMPORT + ", unquote"

ANCHOR_FILENAME = (
    '            filename = ch["ourn"].split(":")[-1] if ":" in ch.get("ourn", "") '
    'else ch.get("reference_id", "").split("/")[-1]\n'
)
REPLACE_FILENAME = (
    ANCHOR_FILENAME
    + "            filename = unquote(filename).split('/')[-1]  # ODL: decode %2f, keep basename\n"
)

# The engine packages the EPUB with shutil.make_archive, which neither places
# "mimetype" first nor stores it uncompressed. The OCF spec requires both;
# strict readers (notably Apple Books) can reject a non-conformant container.
# Replace the archive step with a hand-built zip: mimetype first + STORED,
# everything else DEFLATED.
ANCHOR_EPUB = (
    "        shutil.make_archive(zip_file, 'zip', self.BOOK_PATH)\n"
    '        os.rename(zip_file + ".zip", os.path.join(self.BOOK_PATH, self.book_id) + ".epub")\n'
)
REPLACE_EPUB = '''        import zipfile as _zipfile  # ODL: write a spec-compliant OCF container
        epub_name = self.book_id + ".epub"
        epub_path = os.path.join(self.BOOK_PATH, epub_name)
        if os.path.isfile(epub_path):
            os.remove(epub_path)
        with _zipfile.ZipFile(epub_path, "w", _zipfile.ZIP_DEFLATED) as _zf:
            _zf.write(
                os.path.join(self.BOOK_PATH, "mimetype"), "mimetype",
                compress_type=_zipfile.ZIP_STORED,
            )
            for _root, _dirs, _files in os.walk(self.BOOK_PATH):
                for _name in _files:
                    _rel = os.path.relpath(os.path.join(_root, _name), self.BOOK_PATH)
                    if _rel in ("mimetype", epub_name):
                        continue
                    _zf.write(os.path.join(_root, _name), _rel, compress_type=_zipfile.ZIP_DEFLATED)
'''

# link_replace routes any link whose path merely *contains* "cover"/"images"/
# "graphics" into the Images/ folder, even when the link targets an HTML content
# page (e.g. a nav link to cover.xhtml, or a cross-reference to ch05.html).
# That produces dead internal links (Images/cover.xhtml, Images/ch05.html) even
# though the real page is present at the top level. Exclude .html/.xhtml targets
# from image routing so they fall through to the content-link branch; genuine
# image files (including SVGs under an images/ path) are unaffected.
ANCHOR_LINK = (
    '                if any(x in link for x in ["cover", "images", "graphics"]) or \\\n'
    "                        self.is_image_link(link):\n"
)
REPLACE_LINK = (
    '                _odl_target = link.split("#")[0].lower()\n'
    '                if (any(x in link for x in ["cover", "images", "graphics"])\n'
    "                        or self.is_image_link(link)) \\\n"
    '                        and not _odl_target.endswith((".html", ".xhtml")):\n'
)

ANCHOR_COOKIES_FILE = 'COOKIES_FILE = os.path.join(PATH, "cookies.json")'
REPLACE_COOKIES_FILE = (
    'COOKIES_FILE = os.environ.get("ODL_COOKIE_FILE") '
    'or os.path.join(PATH, "cookies.json")'
)

# Anchor: the start of requests_provider, the single chokepoint every HTTP
# request flows through (check_login, get_book_info, get_html, cover, etc.).
ANCHOR_PROVIDER = (
    "    def requests_provider(self, url, is_post=False, data=None, "
    "perform_redirect=True, **kwargs):\n"
    "        try:\n"
)

RELOAD_METHOD = '''    def _odl_reload_cookies(self):
        """Reload the cookie file into the session jar if it changed on disk."""
        path = os.environ.get("ODL_COOKIE_FILE")
        if not path:
            return
        try:
            mtime = os.path.getmtime(path)
        except OSError:
            return
        if mtime <= getattr(self, "_odl_cookie_mtime", 0):
            return
        try:
            with open(path) as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            return
        if isinstance(data, dict) and data:
            self.session.cookies.update(data)
            self._odl_cookie_mtime = mtime

'''

# Retry wrapper. O'Reilly is fronted by Akamai Bot Manager, which returns
# intermittent 403/429 even for valid sessions; failures are probabilistic, not
# tied to a specific URL (the same page flips 403 -> 200 across attempts). The
# original engine calls display.exit() on the first non-200 and aborts the
# entire book, so we retry transient blocks with exponential backoff. A 401/404
# is NOT retried (genuinely unauthorized / missing), only 403/429 and the
# connection-error sentinel (the int 0 returned by the request path below).
RETRY_WRAPPER = '''    _ODL_RETRY_DELAYS = (2, 5, 10, 20, 40, 60)
    _ODL_RETRY_STATUSES = (403, 429)

    def requests_provider(self, url, is_post=False, data=None, perform_redirect=True, **kwargs):
        import time as _time
        attempt = 0
        while True:
            response = self._odl_request_once(
                url, is_post=is_post, data=data,
                perform_redirect=perform_redirect, **kwargs
            )
            blocked = (
                response == 0
                or getattr(response, "status_code", None) in self._ODL_RETRY_STATUSES
            )
            if not blocked or attempt >= len(self._ODL_RETRY_DELAYS):
                return response
            wait = self._ODL_RETRY_DELAYS[attempt]
            code = getattr(response, "status_code", "conn-error")
            self.display.info(
                "Transient block (%s); retry %d/%d in %ds: %s" % (
                    code, attempt + 1, len(self._ODL_RETRY_DELAYS), wait, url
                ),
                state=True,
            )
            _time.sleep(wait)
            attempt += 1

'''

# Replace the anchor with: reload method + retry wrapper + the original method
# body renamed to _odl_request_once (with the cookie reload call prepended).
# The body's existing redirect recursion still calls self.requests_provider,
# so redirect targets also flow through the retry wrapper.
REPLACE_PROVIDER = (
    RELOAD_METHOD
    + RETRY_WRAPPER
    + "    def _odl_request_once(self, url, is_post=False, data=None, "
    "perform_redirect=True, **kwargs):\n"
    "        try:\n"
    "            self._odl_reload_cookies()\n"
)


def main(target: str) -> int:
    path = Path(target)
    src = path.read_text()

    if "_odl_reload_cookies" in src:
        print(f"[patch] {target} already patched; skipping")
        return 0

    if ANCHOR_COOKIES_FILE not in src:
        sys.exit(f"[patch] FAILED: COOKIES_FILE anchor not found in {target}")
    if ANCHOR_PROVIDER not in src:
        sys.exit(f"[patch] FAILED: requests_provider anchor not found in {target}")
    if ANCHOR_IMPORT not in src:
        sys.exit(f"[patch] FAILED: urllib.parse import anchor not found in {target}")
    if ANCHOR_FILENAME not in src:
        sys.exit(f"[patch] FAILED: chapter filename anchor not found in {target}")
    if ANCHOR_EPUB not in src:
        sys.exit(f"[patch] FAILED: epub packaging anchor not found in {target}")
    if ANCHOR_LINK not in src:
        sys.exit(f"[patch] FAILED: link_replace anchor not found in {target}")

    src = src.replace(ANCHOR_COOKIES_FILE, REPLACE_COOKIES_FILE, 1)
    src = src.replace(ANCHOR_PROVIDER, REPLACE_PROVIDER, 1)
    src = src.replace(ANCHOR_IMPORT, REPLACE_IMPORT, 1)
    src = src.replace(ANCHOR_FILENAME, REPLACE_FILENAME, 1)
    src = src.replace(ANCHOR_EPUB, REPLACE_EPUB, 1)
    src = src.replace(ANCHOR_LINK, REPLACE_LINK, 1)

    path.write_text(src)
    print(f"[patch] applied cookie hot-reload + Akamai retry + blank-page + OCF + link fix to {target}")
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit("usage: patch_safaribooks.py <path-to-safaribooks.py>")
    raise SystemExit(main(sys.argv[1]))
