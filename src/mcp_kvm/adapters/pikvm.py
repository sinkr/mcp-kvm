"""PiKVM adapter — control a remote machine via PiKVM / GLKVM (kvmd) hardware.

PiKVM/GLKVM HTTP REST API details (https://docs.pikvm.org/api/):
  - Mouse coordinates: -32768..32767 signed absolute integers (0,0 = center)
  - Authentication: HTTP Basic Auth (or X-KVMD-User / X-KVMD-Passwd)
  - HID events: POST /api/hid/events/* using query parameters
  - Text input: POST /api/hid/print?keymap=<layout> with raw text/plain body
  - Screenshot: GET /api/streamer/snapshot (auto-wakes ustreamer via /api/ws on 503)
  - Power: POST /api/atx/power?action=on|off|off_hard|reset_hard&wait=1
"""

from __future__ import annotations

import asyncio
import base64
import io
import logging
import os
import ssl
from typing import Optional

from mcp_kvm.adapters.base import KVMAdapter, Screenshot, ScreenSize
from mcp_kvm.adapters.blikvm import _KEY_MAP
from mcp_kvm.config import Config

logger = logging.getLogger("mcp_kvm.pikvm")

# PiKVM USB HID absolute coordinate range: -32768..32767 (0, 0 = center)
_COORD_MIN = -32768
_COORD_MAX = 32767


class PiKVMAdapter(KVMAdapter):
    """PiKVM / GLKVM (kvmd) adapter — full hardware KVM control."""

    name = "pikvm"

    @property
    def has_power_control(self) -> bool:
        return True

    def __init__(self, config: Config):
        self.config = config
        if not config.kvm_host:
            raise RuntimeError("PiKVM adapter requires KVM_HOST env var.")
        try:
            import httpx  # noqa: F401
        except ImportError as exc:
            raise RuntimeError(
                "PiKVM adapter requires httpx. Install with: pip install mcp-kvm[pikvm]"
            ) from exc

        raw_host = config.kvm_host.rstrip("/")
        if raw_host.startswith(("http://", "https://")):
            self._base_url = raw_host
            self._host = raw_host.split("://", 1)[1]
        else:
            self._host = raw_host
            self._base_url = f"https://{raw_host}"
        self._user = config.kvm_user or "admin"
        self._password = config.kvm_password or ""
        self._verify = config.kvm_verify_ssl
        self._client: Optional["httpx.AsyncClient"] = None
        # Dimensions of the screenshot coordinate space reported to callers
        self._screen_w: int = 0
        self._screen_h: int = 0

    def _ssl_verify(self):
        if not self._verify:
            return False
        ca_file = os.environ.get("KVM_CA_BUNDLE") or os.environ.get("SSL_CERT_FILE")
        if ca_file:
            return ssl.create_default_context(cafile=ca_file)
        return True

    async def _get_client(self):
        import httpx

        if self._client is None:
            self._client = httpx.AsyncClient(
                base_url=self._base_url,
                auth=(self._user, self._password),
                verify=self._ssl_verify(),
                follow_redirects=True,
                timeout=15.0,
            )
        return self._client

    @staticmethod
    def _check_response(resp) -> None:
        resp.raise_for_status()
        ct = resp.headers.get("content-type", "")
        if "application/json" in ct:
            payload = resp.json()
            if isinstance(payload, dict) and payload.get("ok") is False:
                res = payload.get("result") or {}
                err = res.get("error", "PiKVMError")
                msg = res.get("error_msg", str(res))
                raise RuntimeError(f"PiKVM API error ({err}): {msg}")

    async def _get(self, path: str, **kw):
        client = await self._get_client()
        return await client.get(path, **kw)

    async def _post(
        self,
        path: str,
        params: dict | None = None,
        content: bytes | None = None,
        content_type: str | None = None,
    ):
        client = await self._get_client()
        headers = {}
        if content_type:
            headers["Content-Type"] = content_type
        if content is not None:
            resp = await client.post(path, content=content, params=params, headers=headers)
        else:
            resp = await client.post(path, params=params, headers=headers)
        self._check_response(resp)
        return resp

    async def close(self) -> None:
        if self._client:
            await self._client.aclose()
            self._client = None

    # ── Screenshot ────────────────────────────────────────────────────────

    async def _wake_streamer_and_snapshot(self):
        """Handle 503 from /api/streamer/snapshot cleanly: check HDMI signal or wake via /api/ws."""
        st_resp = await self._get("/api/streamer")
        if st_resp.status_code == 200:
            st_data = (st_resp.json().get("result") or {}).get("streamer")
            if isinstance(st_data, dict):
                hdmi = st_data.get("hdmi") or {}
                if hdmi.get("signal") is False:
                    raise RuntimeError(
                        "KVM reports no HDMI signal (target display may be asleep or powered off; "
                        "try mouse_move or send_key to wake it)."
                    )

        try:
            import websockets
        except ImportError:
            return await self._get("/api/streamer/snapshot", params={"allow_offline": "1"})

        ws_scheme = "wss" if self._base_url.startswith("https://") else "ws"
        ws_url = f"{ws_scheme}://{self._host}/api/ws"
        basic = base64.b64encode(f"{self._user}:{self._password}".encode()).decode()
        ssl_ctx = None
        if ws_scheme == "wss":
            verify = self._ssl_verify()
            if isinstance(verify, ssl.SSLContext):
                ssl_ctx = verify
            else:
                ssl_ctx = (
                    ssl.create_default_context() if verify else ssl._create_unverified_context()
                )

        async with websockets.connect(
            ws_url,
            additional_headers={"Authorization": f"Basic {basic}"},
            ssl=ssl_ctx,
            open_timeout=5,
        ):
            for _ in range(4):
                await asyncio.sleep(0.5)
                resp = await self._get("/api/streamer/snapshot")
                if resp.status_code == 200:
                    return resp
        return await self._get("/api/streamer/snapshot", params={"allow_offline": "1"})

    async def screenshot(self) -> Screenshot:
        resp = await self._get("/api/streamer/snapshot")
        if resp.status_code == 503:
            logger.info("Streamer snapshot returned 503; checking HDMI signal / waking via /api/ws")
            resp = await self._wake_streamer_and_snapshot()
        self._check_response(resp)
        data = resp.content

        from PIL import Image

        img = Image.open(io.BytesIO(data))

        max_w = self.config.screenshot_max_width
        if img.width > max_w:
            ratio = max_w / img.width
            img = img.resize((max_w, int(img.height * ratio)), Image.Resampling.LANCZOS)

        # Store the resized dimensions so pixel coordinates from take_screenshot() map 1:1
        self._screen_w, self._screen_h = img.size

        buf = io.BytesIO()
        img.convert("RGB").save(
            buf, format="JPEG", quality=self.config.screenshot_quality, optimize=True
        )
        return Screenshot(
            data=buf.getvalue(), mime_type="image/jpeg", width=img.width, height=img.height
        )

    async def _ensure_screen_size(self) -> None:
        """Seed screenshot coordinate dimensions from /api/streamer if not yet known."""
        if self._screen_w > 0 and self._screen_h > 0:
            return
        try:
            resp = await self._get("/api/streamer")
            if resp.status_code == 200:
                st = (resp.json().get("result") or {}).get("streamer") or {}
                res = (st.get("source") or {}).get("resolution") or {}
                w, h = int(res.get("width") or 0), int(res.get("height") or 0)
                if w > 0 and h > 0:
                    max_w = self.config.screenshot_max_width
                    if w > max_w:
                        h = int(h * (max_w / w))
                        w = max_w
                    self._screen_w, self._screen_h = w, h
        except Exception as e:
            logger.debug("Could not seed screen size from /api/streamer: %s", e)

    async def screen_size(self) -> ScreenSize:
        await self._ensure_screen_size()
        if self._screen_w == 0:
            await self.screenshot()
        return ScreenSize(width=self._screen_w, height=self._screen_h)
    # ── Mouse ─────────────────────────────────────────────────────────────

    def _px_to_hid(self, px_x: int, px_y: int) -> tuple[int, int]:
        """Convert pixel coordinates [0..W, 0..H] to PiKVM signed HID range [-32768..32767]."""
        if self._screen_w == 0 or self._screen_h == 0:
            sw, sh = 1920, 1080
        else:
            sw, sh = self._screen_w, self._screen_h
        hid_x = round((px_x / sw) * (_COORD_MAX - _COORD_MIN) + _COORD_MIN)
        hid_y = round((px_y / sh) * (_COORD_MAX - _COORD_MIN) + _COORD_MIN)
        return (
            max(_COORD_MIN, min(_COORD_MAX, hid_x)),
            max(_COORD_MIN, min(_COORD_MAX, hid_y)),
        )

    async def mouse_move(self, x: int, y: int) -> None:
        await self._ensure_screen_size()
        hx, hy = self._px_to_hid(x, y)
        await self._post("/api/hid/events/send_mouse_move", params={"to_x": hx, "to_y": hy})

    async def mouse_click(self, x: int, y: int, button: str = "left", clicks: int = 1) -> None:
        await self._ensure_screen_size()
        hx, hy = self._px_to_hid(x, y)
        for _ in range(clicks):
            await self._post("/api/hid/events/send_mouse_move", params={"to_x": hx, "to_y": hy})
            await asyncio.sleep(0.03)
            await self._post(
                "/api/hid/events/send_mouse_button", params={"button": button, "state": "true"}
            )
            await self._post(
                "/api/hid/events/send_mouse_button", params={"button": button, "state": "false"}
            )
            await asyncio.sleep(0.03)

    async def mouse_scroll(self, x: int, y: int, amount: int) -> None:
        await self._ensure_screen_size()
        hx, hy = self._px_to_hid(x, y)
        await self._post("/api/hid/events/send_mouse_move", params={"to_x": hx, "to_y": hy})
        await self._post(
            "/api/hid/events/send_mouse_wheel", params={"delta_x": 0, "delta_y": amount}
        )

    # ── Keyboard ──────────────────────────────────────────────────────────

    async def type_text(self, text: str) -> None:
        layout = self.config.kvm_keyboard_layout
        await self._post(
            "/api/hid/print",
            params={"keymap": layout},
            content=text.encode("utf-8"),
            content_type="text/plain",
        )

    def _resolve_key(self, key: str) -> str:
        return _KEY_MAP.get(key.lower(), key)

    async def send_key(self, key: str) -> None:
        hid_key = self._resolve_key(key)
        await self._post("/api/hid/events/send_key", params={"key": hid_key, "state": "true"})
        await asyncio.sleep(0.02)
        await self._post("/api/hid/events/send_key", params={"key": hid_key, "state": "false"})

    async def send_shortcut(self, keys: list[str]) -> None:
        hid_keys = [self._resolve_key(k) for k in keys]
        await self._post("/api/hid/events/send_shortcut", params={"keys": ",".join(hid_keys)})

    # ── Power Control (ATX) ───────────────────────────────────────────────

    async def power_on(self) -> None:
        await self._post("/api/atx/power", params={"action": "on", "wait": "1"})

    async def power_off(self, force: bool = False) -> None:
        action = "off_hard" if force else "off"
        await self._post("/api/atx/power", params={"action": action, "wait": "1"})

    async def reboot(self) -> None:
        await self._post("/api/atx/power", params={"action": "reset_hard", "wait": "1"})

    async def get_power_state(self) -> dict:
        try:
            resp = await self._get("/api/atx")
            self._check_response(resp)
            result = resp.json().get("result", {})
            leds = result.get("leds", {})
            return {
                "enabled": result.get("enabled", False),
                "is_on": leds.get("power", False),
                "led_power": leds.get("power", False),
                "led_hdd": leds.get("hdd", False),
            }
        except Exception as e:
            logger.warning("Failed to get power state: %s", e)
            return {"enabled": False, "is_on": False, "led_power": False, "led_hdd": False}
