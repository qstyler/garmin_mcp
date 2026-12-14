"""Ask the MCP client for the Garmin MFA code while the server is running.

When saved tokens are missing or rejected, the server logs in with the
password on a background thread. If Garmin then asks for an MFA code, that
thread waits on an ``MfaBroker`` instead of failing. The next tool call goes
through ``MfaGate``, which asks the user for the code with MCP elicitation
(form mode), hands it to the login thread, and runs the tool once login is
done. Clients without elicitation support get an error that points at
``garmin-mcp-auth``.
"""

import asyncio
import sys
import threading
import time

from mcp import types
from mcp.server.elicitation import AcceptedElicitation, elicit_with_validation
from mcp.server.lowlevel.server import request_ctx
from pydantic import BaseModel, Field

ELICITATION_MESSAGE = (
    "Garmin Connect needs a security code to finish signing in. "
    "Enter the code Garmin just sent you by email or SMS."
)


class MfaCode(BaseModel):
    code: str = Field(description="Security code from Garmin")


class MfaBroker:
    """Hands an MFA code from a tool call to the background login thread."""

    def __init__(self, wait_timeout=1800.0):
        # Garmin's code expires after 30 minutes, so waiting longer is useless.
        self._wait_timeout = wait_timeout
        self._needed = threading.Event()
        self._submitted = threading.Event()
        self._code = None
        # True once a login attempt reached the MFA step; lets the gate start
        # a fresh login (and a fresh code) after that attempt failed.
        self.attempted = False

    def request_code(self) -> str:
        """Block the login thread until a code is submitted."""
        self.attempted = True
        self._code = None
        self._submitted.clear()
        self._needed.set()
        print(
            "Garmin MFA required: the next tool call will ask the MCP client "
            "for the code (elicitation).",
            file=sys.stderr,
        )
        try:
            if not self._submitted.wait(self._wait_timeout):
                raise RuntimeError("Garmin MFA code was not entered in time.")
            return self._code
        finally:
            self._needed.clear()

    def needs_code(self) -> bool:
        return self._needed.is_set()

    def submit(self, code: str) -> None:
        self._code = code
        self._submitted.set()


class MfaGate:
    """Runs before every tool call; elicits the MFA code when login needs it."""

    def __init__(self, pending_client, broker, settle_timeout=90.0, poll=0.2, stateless_http=False):
        self._pending = pending_client
        # Stateless Streamable HTTP cannot route the client's elicitation
        # answer back to this request, so the request would hang.
        self._stateless_http = stateless_http
        self._broker = broker
        self._settle_timeout = settle_timeout
        self._poll = poll
        self._lock = None

    async def _settle(self, stop_on_code_request: bool) -> None:
        """Wait until login is done or (optionally) waiting for a code."""
        deadline = time.monotonic() + self._settle_timeout
        while self._pending.login_state() == "pending":
            if stop_on_code_request and self._broker.needs_code():
                return
            if time.monotonic() >= deadline:
                return
            await asyncio.sleep(self._poll)

    async def ensure_login(self) -> None:
        if self._pending.login_state() == "ready":
            return
        try:
            ctx = request_ctx.get()
        except LookupError:
            return
        if self._lock is None:
            self._lock = asyncio.Lock()
        async with self._lock:
            if self._pending.login_state() == "failed" and self._broker.attempted:
                # The last attempt failed at the MFA step (wrong or expired
                # code): log in again, which makes Garmin send a new code.
                self._broker.attempted = False
                self._pending.restart()
            await self._settle(stop_on_code_request=True)
            if not self._broker.needs_code():
                return
            if self._stateless_http:
                raise RuntimeError(
                    "Garmin needs an MFA code, but elicitation does not work with "
                    "GARMIN_MCP_STATELESS_HTTP=true. Set it to false, or run "
                    "'garmin-mcp-auth', then restart the server."
                )
            supported = ctx.session.check_client_capability(
                types.ClientCapabilities(elicitation=types.ElicitationCapability())
            )
            if not supported:
                raise RuntimeError(
                    "Garmin needs an MFA code, but this MCP client does not support "
                    "elicitation. Run 'garmin-mcp-auth', then restart the server."
                )
            result = await elicit_with_validation(
                session=ctx.session,
                message=ELICITATION_MESSAGE,
                schema=MfaCode,
                related_request_id=ctx.request_id,
            )
            if not isinstance(result, AcceptedElicitation) or not result.data.code.strip():
                raise RuntimeError(
                    "Garmin MFA code was not provided. Call the tool again to enter it."
                )
            self._broker.submit(result.data.code.strip())
            await self._settle(stop_on_code_request=False)
            if self._pending.login_state() == "failed":
                raise RuntimeError(
                    "Garmin rejected the MFA code. Call the tool again to get a new code."
                )
