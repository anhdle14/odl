"""odl - O'Reilly Downloader.

A minimal, functional clone of the kirinnee/oreilly-downloader wrapper whose
headline feature is fully automated cookie capture via Playwright.

Subcommands:
    odl auth                 Open a browser, log in, write cookie.json.
    odl download <book_id>   Download a book (EPUB and/or PDF) using cookie.json.
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

# safaribooks fork that targets O'Reilly's current /api/v2/epubs/ API.
# The upstream lorenzodifuccia build still calls the retired /api/v1/book/
# endpoint and fails with a JSONDecodeError on "Retrieving book info...".
FORK_REPO = "https://github.com/sohailnajar/safaribooks.git"
FORK_BRANCH = "migrate-to-api-v2"
IMAGE_TAG = "odl/safaribooks:v2"

ROOT = Path(__file__).resolve().parent.parent.parent
DEFAULT_COOKIE = Path("cookie.json")
DEFAULT_PROFILE = Path(".odl-profile")
DEFAULT_OUTPUT_DIR = Path("output")


def _image_exists(tag: str) -> bool:
    r = subprocess.run(
        ["docker", "image", "inspect", tag],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return r.returncode == 0


def _ensure_image() -> None:
    if _image_exists(IMAGE_TAG):
        return
    print(f"[*] Building Docker image {IMAGE_TAG} (first run only)...")
    r = subprocess.run(["docker", "build", "-t", IMAGE_TAG, str(ROOT)])
    if r.returncode != 0:
        raise SystemExit("[!] Docker image build failed.")


def cmd_auth(args: argparse.Namespace) -> int:
    from .auth import capture

    capture(
        Path(args.output),
        profile_dir=None if args.no_profile else Path(args.profile),
        timeout_s=args.timeout,
        headless=args.headless,
    )
    return 0


def cmd_download(args: argparse.Namespace) -> int:
    from .auth import cookie_is_fresh, ensure_fresh_cookies

    cookie = Path(args.cookie)
    profile = Path(args.profile)

    if args.no_refresh:
        if not cookie.is_file():
            raise SystemExit(
                f"[!] {cookie} not found. Run `odl auth` first to capture cookies."
            )
        if not cookie_is_fresh(cookie, skew_s=0):
            print("[!] Warning: orm-jwt looks expired and --no-refresh was set.")
    else:
        ok = ensure_fresh_cookies(
            cookie,
            profile_dir=profile,
            skew_s=args.skew,
            interactive=not args.non_interactive,
        )
        if not ok:
            raise SystemExit(
                "[!] Could not obtain fresh cookies. Run `odl auth` to log in."
            )

    _ensure_image()

    base = _output_base(args)
    base.parent.mkdir(parents=True, exist_ok=True)
    epub = base.with_suffix(".epub")

    # Live refresh needs the persistent profile to silently re-mint cookies.
    live = not args.no_refresh and not args.no_live and profile.exists()
    print(f"[*] Downloading book {args.book_id} -> {epub}")
    print("    (output is buffered; expect a long quiet stretch)")
    if live:
        proc_rc = _download_live(args, cookie, profile, epub)
    else:
        proc_rc = _download_oneshot(args, cookie, epub)

    if proc_rc != 0 or not epub.is_file() or epub.stat().st_size == 0:
        raise SystemExit(
            "[!] Download failed or produced an empty file. "
            "Your session may have fully expired - re-run `odl auth`."
        )
    print(f"[+] EPUB: {epub} ({epub.stat().st_size / 1_048_576:.1f} MB)")

    if args.format in ("pdf", "both"):
        pdf = base.with_suffix(".pdf")
        print(f"[*] Converting to PDF -> {pdf}")
        print("    (Calibre render; can take a few minutes for large books)")
        rc = _convert_to_pdf(epub, pdf)
        if rc != 0 or not pdf.is_file() or pdf.stat().st_size == 0:
            raise SystemExit("[!] PDF conversion failed.")
        print(f"[+] PDF:  {pdf} ({pdf.stat().st_size / 1_048_576:.1f} MB)")
        if args.format == "pdf":
            epub.unlink(missing_ok=True)
            print("[*] Removed intermediate EPUB (format=pdf).")

    return 0


def _output_base(args: argparse.Namespace) -> Path:
    """Resolve the output path stem (no extension) for this download.

    Outputs default to the output dir (output/) named by book id. An explicit
    -o wins; a bare -o name with no directory is still nested under the output
    dir, and any .epub/.pdf extension on -o is stripped (the format sets it).
    """
    out_dir = Path(args.output_dir)
    if args.output:
        p = Path(args.output)
        if p.suffix.lower() in (".epub", ".pdf"):
            p = p.with_suffix("")
        if p.parent == Path("."):
            p = out_dir / p.name
        return p
    return out_dir / args.book_id


def _convert_to_pdf(epub: Path, pdf: Path) -> int:
    """Convert EPUB -> PDF with Calibre inside the image.

    The output directory is bind-mounted and ebook-convert writes the PDF there
    directly; the two files share a directory by construction.
    """
    work = epub.resolve().parent
    proc = subprocess.run(
        [
            "docker", "run", "--rm",
            "-v", f"{work}:/work",
            IMAGE_TAG, "odl-convert",
            f"/work/{epub.name}", f"/work/{pdf.name}",
        ]
    )
    return proc.returncode


def _download_oneshot(args: argparse.Namespace, cookie: Path, out: Path) -> int:
    """Pipe cookies once via stdin (no mid-download refresh)."""
    with cookie.open("rb") as cin, out.open("wb") as fout:
        proc = subprocess.run(
            ["docker", "run", "--rm", "-i", IMAGE_TAG, "sso", args.book_id],
            stdin=cin,
            stdout=fout,
        )
    return proc.returncode


def _download_live(
    args: argparse.Namespace, cookie: Path, profile: Path, out: Path
) -> int:
    """Download with a bind-mounted cookie file the host keeps fresh.

    A background thread silently re-mints cookies from the persistent browser
    profile shortly before the orm-jwt expires and atomically replaces the
    mounted file; the patched safaribooks reloads it on its next request.
    """
    from .auth import LEARNING_URL, capture, cookie_is_fresh

    live_dir = Path(tempfile.mkdtemp(prefix="odl-cookies-"))
    live_file = live_dir / "cookies.json"
    shutil.copyfile(cookie, live_file)

    stop = threading.Event()

    def refresher() -> None:
        # Refresh a little earlier than the download's start-skew so a fresh
        # token is always in place before the old one lapses.
        skew = max(args.skew, 180)
        while not stop.wait(30):
            if cookie_is_fresh(live_file, skew_s=skew):
                continue
            try:
                capture(
                    live_file,
                    profile_dir=profile,
                    timeout_s=45,
                    headless=True,
                    start_url=LEARNING_URL,
                    quiet=True,
                )
                # Mirror the refreshed cookies back to the user's file too.
                shutil.copyfile(live_file, cookie)
            except SystemExit:
                # Saved session itself expired; let the download run until it
                # can no longer authenticate.
                pass

    thread = threading.Thread(target=refresher, daemon=True)
    thread.start()
    try:
        with out.open("wb") as fout:
            proc = subprocess.run(
                [
                    "docker", "run", "--rm", "-i",
                    "-v", f"{live_dir}:/cookies",
                    "-e", "ODL_COOKIE_FILE=/cookies/cookies.json",
                    IMAGE_TAG, "sso", args.book_id,
                ],
                stdin=subprocess.DEVNULL,
                stdout=fout,
            )
    finally:
        stop.set()
        thread.join(timeout=5)
        shutil.rmtree(live_dir, ignore_errors=True)
    return proc.returncode


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="odl", description=__doc__.splitlines()[1])
    sub = p.add_subparsers(dest="command", required=True)

    a = sub.add_parser("auth", help="capture cookies via a Playwright browser")
    a.add_argument("-o", "--output", default=str(DEFAULT_COOKIE),
                   help="cookie file to write (default: cookie.json)")
    a.add_argument("--profile", default=str(DEFAULT_PROFILE),
                   help="persistent browser profile dir (remembers login)")
    a.add_argument("--no-profile", action="store_true",
                   help="use a throwaway browser context (no saved login)")
    a.add_argument("--timeout", type=int, default=600,
                   help="seconds to wait for login (default: 600)")
    a.add_argument("--headless", action="store_true",
                   help="run headless (only works if login needs no UI)")
    a.set_defaults(func=cmd_auth)

    d = sub.add_parser("download", help="download a book (EPUB and/or PDF)")
    d.add_argument("book_id", help="O'Reilly book id (the number in the URL)")
    d.add_argument("-o", "--output",
                   help="output path/basename; the extension is set by "
                        "--format (default: <output-dir>/<book_id>)")
    d.add_argument("--output-dir", default=str(DEFAULT_OUTPUT_DIR),
                   help="directory for outputs (default: output/)")
    d.add_argument("-f", "--format", choices=("epub", "pdf", "both"),
                   default="epub",
                   help="output format (default: epub). pdf/both convert the "
                        "EPUB with Calibre; pdf drops the intermediate EPUB")
    d.add_argument("-c", "--cookie", default=str(DEFAULT_COOKIE),
                   help="cookie file to use (default: cookie.json)")
    d.add_argument("--profile", default=str(DEFAULT_PROFILE),
                   help="persistent browser profile for silent refresh "
                        "(default: .odl-profile)")
    d.add_argument("--skew", type=int, default=120,
                   help="refresh if the orm-jwt expires within this many "
                        "seconds (default: 120)")
    d.add_argument("--no-refresh", action="store_true",
                   help="do not auto-refresh cookies before downloading")
    d.add_argument("--no-live", action="store_true",
                   help="disable mid-download cookie refresh (one-shot cookies)")
    d.add_argument("--non-interactive", action="store_true",
                   help="never open a browser; fail if a silent refresh "
                        "cannot renew the cookies")
    d.set_defaults(func=cmd_download)

    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
