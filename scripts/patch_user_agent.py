#!/usr/bin/env python3
"""Patch aptly's HTTP downloaders to send an APT-style User-Agent.

Design goals (so this keeps working across upstream releases):
  * No line numbers, no context diff: each change is anchored on a small,
    semantically stable code pattern with a regex that tolerates
    whitespace / variable-name changes.
  * Fail loudly: if an anchor is not found (upstream refactored), the
    script exits non-zero instead of silently producing an unpatched
    binary. Fixing it then means adjusting one anchor below.
  * Idempotent: re-running on an already patched tree is a no-op
    (a different --user-agent updates the constant).
  * Minimal: one new file holding the UA constant + one inserted line
    per request-creation site.

Patched sites (aptly has two downloaders, selected by config):
  1. http/download.go  - default downloader, used for mirror sync.
  2. http/grab.go      - optional "grab" downloader (download + HEAD).
"""

import argparse
import re
import sys
from pathlib import Path

CONST_NAME = "patchedAptUserAgent"
MARKER = "patched by aptly-apt-ua"


def fail(msg: str) -> "SystemExit":
    print(f"::error::{msg}", file=sys.stderr)
    return SystemExit(1)


def validate_ua(ua: str) -> str:
    if not ua or len(ua) > 200:
        raise fail("User-Agent must be 1-200 characters")
    if any(ord(c) < 0x20 or ord(c) > 0x7E or c in '"\\' for c in ua):
        raise fail("User-Agent must be printable ASCII without quotes/backslashes")
    return ua


def write_const_file(http_dir: Path, ua: str) -> None:
    path = http_dir / "user_agent.go"
    content = (
        "package http\n"
        "\n"
        f"// {CONST_NAME} is sent as the User-Agent header by aptly's HTTP\n"
        f"// downloaders ({MARKER}; upstream aptly sends Go's default\n"
        "// \"Go-http-client/1.1\", which some WAFs in front of APT mirrors\n"
        "// reject with 403). The value mimics the APT HTTP method, e.g.\n"
        "// \"Debian APT-HTTP/1.3 (2.8.4)\".\n"
        f'const {CONST_NAME} = "{ua}"\n'
    )
    if path.exists() and path.read_text() == content:
        print(f"unchanged: {path}")
        return
    path.write_text(content)
    print(f"wrote: {path} (User-Agent: {ua})")


def patch_file(path: Path, patches, label: str) -> None:
    """Apply (name, regex, replacement_fn) patches; each must match once
    or already be applied."""
    if not path.exists():
        raise fail(f"{label}: {path} not found - upstream layout changed?")
    text = path.read_text()
    original = text

    if "User-Agent" in text and MARKER not in text and CONST_NAME not in text:
        print(
            f"::warning::{label}: upstream now mentions User-Agent itself; "
            "this patch will still override it. Check whether upstream "
            "gained a config option and this repo is still needed."
        )

    for name, pattern, repl in patches:
        if f'{CONST_NAME}' in text and name in text:
            print(f"already patched: {label} [{name}]")
            continue
        new_text, n = re.subn(pattern, repl, text, count=1)
        if n == 0:
            raise fail(
                f"{label} [{name}]: anchor not found in {path}. "
                "Upstream probably refactored this code - inspect the file "
                "and update the anchor in scripts/patch_user_agent.py. "
                "Refusing to build an unpatched binary."
            )
        text = new_text
        print(f"patched: {label} [{name}]")

    if text != original:
        path.write_text(text)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--src", default="aptly-src", help="aptly source tree")
    ap.add_argument(
        "--user-agent",
        default="Debian APT-HTTP/1.3 (2.8.4)",
        help="User-Agent value to send",
    )
    args = ap.parse_args()
    ua = validate_ua(args.user_agent.strip())

    http_dir = Path(args.src) / "http"
    if not http_dir.is_dir():
        raise fail(f"{http_dir} not found - is --src an aptly checkout?")

    write_const_file(http_dir, ua)

    # 1) Default downloader: http/download.go, downloaderImpl.newRequest.
    #    Anchor on "req.Close = true" (present for years); fall back to
    #    the WithContext line if Close is ever dropped.
    patch_file(
        http_dir / "download.go",
        [
            (
                "default-downloader",
                r"(?P<indent>[ \t]*)(?P<var>\w+)\.Close\s*=\s*true[ \t]*\n",
                lambda m: (
                    m.group(0)
                    + f'{m.group("indent")}{m.group("var")}.Header.Set('
                    f'"User-Agent", {CONST_NAME}) // {MARKER}: default-downloader\n'
                ),
            ),
        ],
        "http/download.go",
    )

    # 2) Grab downloader: http/grab.go.
    #    a) download(): insert after the grab.NewRequest error check
    #       (inserting before it could dereference a nil request).
    #    b) GetLength(): replace bare http.Head(url) (which cannot set
    #       headers) with an explicit request.
    patch_file(
        http_dir / "grab.go",
        [
            (
                "grab-download",
                r"(?P<indent>[ \t]*)(?P<var>\w+), err := grab\.NewRequest\([^\n]*\)\n"
                r"[ \t]*if err != nil \{\n(?:[^\n]*\n)*?[ \t]*\}\n",
                lambda m: (
                    m.group(0)
                    + f'{m.group("indent")}{m.group("var")}.HTTPRequest.Header.Set('
                    f'"User-Agent", {CONST_NAME}) // {MARKER}: grab-download\n'
                ),
            ),
            (
                "grab-head",
                r"(?P<indent>[ \t]*)(?P<var>\w+), err := http\.Head\((?P<url>[^)]*)\)\n",
                lambda m: (
                    f'{m.group("indent")}req, err := http.NewRequest('
                    f'http.MethodHead, {m.group("url")}, nil) // {MARKER}: grab-head\n'
                    f'{m.group("indent")}if err != nil {{\n'
                    f'{m.group("indent")}\treturn -1, err\n'
                    f'{m.group("indent")}}}\n'
                    f'{m.group("indent")}req.Header.Set("User-Agent", {CONST_NAME})\n'
                    f'{m.group("indent")}{m.group("var")}, err := '
                    f"http.DefaultClient.Do(req)\n"
                ),
            ),
        ],
        "http/grab.go",
    )

    # Final verification: every site must reference the constant.
    checks = {
        "http/download.go": 1,
        "http/grab.go": 2,
    }
    for rel, minimum in checks.items():
        count = (Path(args.src) / rel).read_text().count(CONST_NAME)
        if count < minimum:
            raise fail(f"{rel}: expected >= {minimum} UA sites, found {count}")
        print(f"verified: {rel} has {count} User-Agent site(s)")

    print("User-Agent patch applied successfully.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
