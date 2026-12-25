"""Chrome DevTools Protocol screenshot capture with landing validation."""

from __future__ import annotations

import asyncio
import base64
import json
import os
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import websockets

CDP = "http://127.0.0.1:9222"


class CaptureRejected(RuntimeError):
    """The browser rendered a different or unsafe page."""


# Three tiers of challenge detection, because WHERE a marker appears decides
# whether it means anything. "sign in" as a bare body substring refused every
# sold page containing a listing like "vintage tin sign in original frame" —
# advertising signs are a live category for this shop, so the guard was
# blocking exactly the evidence it existed to protect. A guard that cries wolf
# gets suppressed; scope each marker to the narrowest surface that is actually
# diagnostic.
CHALLENGE_URL_PATHS = ("/signin", "/login", "/splashui", "/challenge")
CHALLENGE_TITLE_MARKERS = (
    "captcha", "security measure", "pardon our interruption",
    "sign in", "verify you are human", "access denied",
)
CHALLENGE_BODY_MARKERS = (
    "pardon our interruption", "verify you are human",
)


def validate_capture_landing(
    requested_url: str,
    landed_url: str,
    title: str,
    body: str,
    expected_markers: tuple[str, ...] = (),
) -> None:
    requested = urllib.parse.urlparse(requested_url)
    landed = urllib.parse.urlparse(landed_url)
    if requested.scheme not in {"http", "https"} or landed.scheme not in {"http", "https"}:
        raise CaptureRejected("capture requires an HTTP(S) page")
    if requested.hostname != landed.hostname:
        raise CaptureRejected(
            f"capture redirected to another host: {landed.hostname or landed_url}"
        )
    path = (landed.path or "").casefold()
    if any(seg in path for seg in CHALLENGE_URL_PATHS):
        raise CaptureRejected(f"challenge or sign-in page detected: url path {path!r}")
    title_cf = title.casefold()
    challenge = next((m for m in CHALLENGE_TITLE_MARKERS if m in title_cf), None)
    if challenge:
        raise CaptureRejected(f"challenge or sign-in page detected in title: {challenge}")
    body_cf = body.casefold()
    challenge = next((m for m in CHALLENGE_BODY_MARKERS if m in body_cf), None)
    if challenge:
        raise CaptureRejected(f"challenge or sign-in page detected: {challenge}")
    visible = f"{title_cf}\n{body_cf}"
    missing = [marker for marker in expected_markers if marker.casefold() not in visible]
    if missing:
        raise CaptureRejected("expected page marker is missing: " + ", ".join(missing))


def atomic_publish_png(out: Path, payload: bytes) -> None:
    if len(payload) < 100 or not payload.startswith(b"\x89PNG\r\n\x1a\n"):
        raise CaptureRejected("Chrome did not return a valid PNG")
    out.parent.mkdir(parents=True, exist_ok=True)
    descriptor, name = tempfile.mkstemp(
        dir=out.parent, prefix=f".{out.name}.", suffix=".partial",
    )
    temporary = Path(name)
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, out)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def open_tab(url: str) -> dict:
    """Create a tab already pointed at the URL, and return its target.

    Navigating an ALREADY-ATTACHED target tears the WebSocket down mid-command
    — Chrome can swap the renderer, which invalidates the session and surfaces
    as a bare ConnectionResetError. Creating the tab pre-navigated sidesteps it
    entirely: attach once, to something that is already where it needs to be.
    """
    req = urllib.request.Request(
        f"{CDP}/json/new?{urllib.parse.quote(url, safe='')}", method="PUT")
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return json.loads(r.read())
    except urllib.error.URLError as e:
        raise SystemExit(
            f"could not open a tab on the CDP endpoint ({e}) — is the dedicated "
            f"Chrome running? see scripts/cdp_capture.py docstring for the launch command")


def close_tab(tid: str) -> None:
    try:
        urllib.request.urlopen(f"{CDP}/json/close/{tid}", timeout=5).read()
    except Exception:
        pass


async def capture(url: str, out: Path, full: bool, wait: float,
                  width: int = 1920, height: int = 1400,
                  expected_markers: tuple[str, ...] = ()) -> dict:
    parsed_req = urllib.parse.urlparse(url or "")
    if parsed_req.scheme not in {"http", "https"} or not parsed_req.hostname:
        raise CaptureRejected("capture requires an HTTP(S) page")
    tab = open_tab(url)
    try:
        ws_url = tab.get("webSocketDebuggerUrl")
        if not ws_url:
            raise CaptureRejected("CDP target did not expose a webSocketDebuggerUrl")
        await asyncio.sleep(wait)
        async with websockets.connect(ws_url, max_size=64 * 1024 * 1024) as ws:
            n = 0

            async def send(method, params=None):
                nonlocal n
                n += 1
                await ws.send(json.dumps({"id": n, "method": method,
                                          "params": params or {}}))
                while True:
                    msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=30.0))
                    if msg.get("id") == n:
                        if "error" in msg:
                            raise RuntimeError(f"{method}: {msg['error']}")
                        return msg.get("result", {})

            await send("Page.enable")
            # The default window is narrower than the aggregate strip, so the
            # right-hand figures - Sell-through and Total sellers - fall off the
            # edge. A screenshot missing the numbers it exists to evidence is not
            # evidence, so force a viewport wide enough to hold the whole row.
            await send("Emulation.setDeviceMetricsOverride",
                       {"width": width, "height": height,
                        "deviceScaleFactor": 2, "mobile": False})
            await asyncio.sleep(1.5)

            # Read back what actually loaded. A redirect to a signin or challenge
            # page still screenshots successfully, and a report carrying a picture
            # of a CAPTCHA while claiming to show comps is worse than no picture.
            info = await send("Runtime.evaluate", {
                "expression": (
                    "JSON.stringify({u:location.href,t:document.title,"
                    "b:(document.body?.innerText||'').slice(0,20000),"
                    "s:document.readyState,c:document.contentType})"
                ),
                "returnByValue": True})
            landed = json.loads(info["result"]["value"])
            if landed.get("s") != "complete" or landed.get("c") != "text/html":
                raise CaptureRejected("page did not finish rendering as HTML")
            validate_capture_landing(
                url, landed["u"], landed.get("t") or "", landed.get("b") or "",
                expected_markers,
            )

            shot = await send("Page.captureScreenshot",
                              {"format": "png", "captureBeyondViewport": bool(full)})
            payload = base64.b64decode(shot["data"], validate=True)
            atomic_publish_png(out, payload)
            return {"bytes": len(payload), **landed}
    finally:
        close_tab(tab["id"])
