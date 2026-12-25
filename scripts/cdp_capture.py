#!/usr/bin/env python3
"""
scripts/cdp_capture.py — screenshot a page to disk, autonomously.

Exists because the comp reports need proof an agent cannot fabricate. Text is
the medium agents make things up in; a screenshot is not. Every other route was
tried and failed:

  - the in-app browser tool reports a successful `save_to_disk` and writes no
    file that exists anywhere on the machine
  - Playwright reaches neither eBay Seller Hub (redirects to a CAPTCHA) nor
    eBay's public sold search ("Pardon Our Interruption") — it is fingerprinted
    as automation before it renders anything
  - OS `screencapture` cannot target the automated browser window, and the one
    attempt captured an unrelated window from another session

What works is a real Chrome, launched once with remote debugging on its own
profile, driven over the DevTools Protocol. Real Chrome is not bot-blocked, and
`Page.captureScreenshot` returns bytes this script writes itself.

Start the browser once:

    /Applications/Google\\ Chrome.app/Contents/MacOS/Google\\ Chrome \\
      --remote-debugging-port=9222 --user-data-dir=$HOME/.btf-chrome-profile \\
      --no-first-run --no-default-browser-check about:blank &

Then:

    python scripts/cdp_capture.py <url> <out.png> [--full] [--wait 3]

The profile persists, so any site needing a login needs it once, by hand, in
that window — never per run, and never per lot.

eBay specifically: the homepage loads fine cookieless, but `LH_Sold=1` searches
and all of Seller Hub redirect to signin. That is eBay gating sold data behind
auth, not a limitation of this script. Sign in once in the dedicated window and
every capture after that is unattended.

The exit code is the contract. 0 means the screenshot is of the page you asked
for; 2 means it landed on a signin or challenge page and the image is NOT comp
data. Callers must check it — a report carrying a picture of a login screen
under the heading "proof" is worse than a report with no picture at all.
"""

import argparse
import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.comps.cdp import (  # noqa: E402, F401
    CDP,
    CHALLENGE_BODY_MARKERS,
    CHALLENGE_TITLE_MARKERS,
    CHALLENGE_URL_PATHS,
    CaptureRejected,
    atomic_publish_png,
    capture,
    close_tab,
    open_tab,
    validate_capture_landing,
)

__all__ = [
    "CDP",
    "CHALLENGE_BODY_MARKERS",
    "CHALLENGE_TITLE_MARKERS",
    "CHALLENGE_URL_PATHS",
    "CaptureRejected",
    "atomic_publish_png",
    "capture",
    "close_tab",
    "main",
    "open_tab",
    "validate_capture_landing",
]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("url")
    ap.add_argument("out")
    ap.add_argument("--full", action="store_true", help="whole scrollable page")
    ap.add_argument("--wait", type=float, default=3.0)
    ap.add_argument("--width", type=int, default=1920)
    ap.add_argument("--height", type=int, default=1400)
    ap.add_argument("--expect", action="append", default=[],
                    help="visible title/body marker required before publication")
    a = ap.parse_args()

    try:
        r = asyncio.run(capture(a.url, Path(a.out), a.full, a.wait,
                                a.width, a.height, tuple(a.expect)))
    except CaptureRejected as exc:
        print(f"  !! CAPTURE REFUSED — {exc}")
        return 2
    print(f"  wrote {a.out}  {r['bytes']:,} bytes")
    print(f"  landed on: {r['t']}")
    print(f"  url:       {r['u'][:110]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
