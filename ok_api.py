"""Client for the Odnoklassniki group messaging Graph API."""

import asyncio
import re
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

import aiohttp


GRAPH_URL = "https://api.ok.ru/graph/"
MESSAGE_CREATED = "MESSAGE_CREATED"
CHAT_ID = re.compile(r"chat:[a-zA-Z0-9_-]{1,128}", re.IGNORECASE)
POLL_SECONDS = 15


class OKAPIError(Exception):
    def __init__(self, status=None, code=None, retry_after=0):
        # Graph requires the token in the URL. Keep URLs, raw bodies and client
        # exceptions out of exception messages and logs.
        super().__init__(f"OK Graph API (HTTP {status}, code {code})")
        self.status = status
        self.code = code
        self.retry_after = retry_after

    @property
    def rate_limited(self):
        return self.status == 429 or self.code in {8, 11, 26}


def retry_after_seconds(header):
    if not header:
        return 0
    try:
        return max(0, int(header))
    except ValueError:
        try:
            until = parsedate_to_datetime(header)
            return max(0, (until - datetime.now(timezone.utc)).total_seconds())
        except (ValueError, TypeError, OverflowError):
            return 0


class OKAPI:
    def __init__(self, session, token, base_url=GRAPH_URL):
        self.session = session
        self.token = token
        self.base_url = base_url

    async def request(self, method, path, *, params=None, payload=None, wait=0):
        headers = {"Content-Type": "application/json;charset=utf-8"} if payload is not None else None
        timeout = aiohttp.ClientTimeout(total=wait + 12, connect=5)
        try:
            async with self.session.request(
                method, self.base_url + path,
                params={"access_token": self.token, **(params or {})},
                json=payload, headers=headers, allow_redirects=False, timeout=timeout,
            ) as response:
                status = response.status
                retry_after = retry_after_seconds(response.headers.get("Retry-After"))
                try:
                    result = await response.json(content_type=None)
                except ValueError:
                    result = None
                error = response.headers.get("invocation-error")
                if error is None and isinstance(result, dict):
                    error = result.get("error_code")
                try:
                    code = int(error) if error is not None else None
                except (ValueError, TypeError, OverflowError):
                    code = None
                if not 200 <= status < 300 or error is not None or not isinstance(result, dict):
                    raise OKAPIError(status, code, retry_after)
                return result
        except (aiohttp.ClientError, asyncio.TimeoutError):
            raise OKAPIError() from None

    async def subscribe(self):
        result = await self.request("POST", "me/subscribe", payload={
            "types": [MESSAGE_CREATED], "longPolling": True,
        })
        if result.get("success") is not True:
            raise OKAPIError()

    async def updates(self, marker):
        params = {
            "types": MESSAGE_CREATED, "count": "10", "timeout": str(POLL_SECONDS), "commit": "false",
        }
        if marker is not None:
            params["marker"] = marker
        result = await self.request("GET", "me/updates", params=params, wait=POLL_SECONDS)
        updates = result.get("updates")
        next_marker = result.get("marker", marker if updates == [] else None)
        if updates == [] and next_marker is None:
            return None, updates
        if not isinstance(next_marker, str) or not isinstance(updates, list):
            raise OKAPIError()
        return next_marker, updates

    async def send_text(self, chat_id, text):
        if not CHAT_ID.fullmatch(chat_id):
            raise ValueError("Invalid OK chat ID")
        result = await self.request("POST", f"{chat_id}/messages", payload={
            "recipient": {"chat_id": chat_id}, "message": {"text": text},
        })
        success = result.get("success", [True] if isinstance(result.get("mid"), str) else None)
        if success is True or (isinstance(success, list) and len(success) == 1 and success[0] is True):
            return
        raise OKAPIError()
