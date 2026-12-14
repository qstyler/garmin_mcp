"""Ask the MCP client for the Garmin MFA code while the server is running.

When saved tokens are missing or rejected, the server logs in with the
password on a background thread. If Garmin then asks for an MFA code, that
thread waits on an ``MfaBroker`` instead of failing. The next tool call goes
through ``MfaGate``, which asks the user for the code with MCP elicitation
(form mode), hands it to the login thread, and runs the tool once login is
done. Clients that cannot answer elicitation (e.g. claude.ai chat with the
1.x SDK, or stateless Streamable HTTP) get an error asking the assistant to
collect the code from the user and pass it to the ``garmin_submit_mfa`` tool.
"""

import asyncio
import sys
import threading
import time

from mcp import types
from mcp.server.elicitation import AcceptedElicitation, elicit_with_validation
from mcp.server.lowlevel.server import request_ctx
from pydantic import BaseModel, Field

SUBMIT_TOOL_NAME = "garmin_submit_mfa"

ASK_FOR_CODE = (
    "Garmin Connect needs an MFA security code to finish signing in; Garmin "
    "has sent it to the user by email or SMS. Ask the user for the code, call "
    f"{SUBMIT_TOOL_NAME} with it, then retry this request."
)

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

    def _get_lock(self) -> asyncio.Lock:
        if self._lock is None:
            self._lock = asyncio.Lock()
        return self._lock

    def _restart_if_mfa_failed(self) -> bool:
        """Start a new login if the last one failed at the MFA step."""
        if self._pending.login_state() == "failed" and self._broker.attempted:
            # Wrong or expired code: log in again, so Garmin sends a new code.
            self._broker.attempted = False
            self._pending.restart()
            return True
        return False

    async def submit_code(self, code: str) -> str:
        """Body of the garmin_submit_mfa tool."""
        code = code.strip()
        if not code:
            raise RuntimeError("The MFA code is empty.")
        async with self._get_lock():
            if self._pending.login_state() == "ready":
                return "Already signed in to Garmin Connect; no MFA code is needed."
            if self._restart_if_mfa_failed():
                await self._settle(stop_on_code_request=True)
                if self._broker.needs_code():
                    raise RuntimeError(
                        "The previous Garmin login attempt had expired or failed, so "
                        "Garmin has just sent a new code. Ask the user for the new "
                        f"code and call {SUBMIT_TOOL_NAME} again."
                    )
            else:
                await self._settle(stop_on_code_request=True)
            if not self._broker.needs_code():
                state = self._pending.login_state()
                if state == "ready":
                    return "Signed in to Garmin Connect; no MFA code was needed."
                if state == "pending":
                    raise RuntimeError("Garmin login is still in progress; try again shortly.")
                raise RuntimeError(
                    "Garmin login failed before asking for an MFA code. "
                    "Run 'garmin-mcp-auth', then restart the server."
                )
            self._broker.submit(code)
            await self._settle(stop_on_code_request=False)
            state = self._pending.login_state()
            if state == "ready":
                return "Signed in to Garmin Connect. Retry the original request."
            if state == "pending":
                raise RuntimeError("Garmin login is still finishing; try again shortly.")
            raise RuntimeError(
                "Garmin rejected the MFA code. Call any Garmin tool to get a new code."
            )

    async def ensure_login(self) -> None:
        if self._pending.login_state() == "ready":
            return
        try:
            ctx = request_ctx.get()
        except LookupError:
            return
        async with self._get_lock():
            self._restart_if_mfa_failed()
            await self._settle(stop_on_code_request=True)
            if not self._broker.needs_code():
                return
            supported = not self._stateless_http and ctx.session.check_client_capability(
                types.ClientCapabilities(elicitation=types.ElicitationCapability())
            )
            if not supported:
                raise RuntimeError(ASK_FOR_CODE)
            result = await elicit_with_validation(
                session=ctx.session,
                message=ELICITATION_MESSAGE,
                schema=MfaCode,
                related_request_id=ctx.request_id,
            )
            if not isinstance(result, AcceptedElicitation) or not result.data.code.strip():
                raise RuntimeError(
                    "Garmin MFA code was not provided. Call the tool again to enter "
                    f"it, or pass it to {SUBMIT_TOOL_NAME}."
                )
            self._broker.submit(result.data.code.strip())
            await self._settle(stop_on_code_request=False)
            if self._pending.login_state() == "failed":
                raise RuntimeError(
                    "Garmin rejected the MFA code. Call the tool again to get a new code."
                )


def register_submit_tool(fastmcp, gate):
    """Register garmin_submit_mfa on the raw FastMCP app.

    Registered outside the tool filter and the MFA gate: it must exist under
    every tool profile, and running the gate first would elicit the very code
    this tool is passing in.
    """

    @fastmcp.tool(
        name=SUBMIT_TOOL_NAME,
        structured_output=False,
        annotations=types.ToolAnnotations(
            readOnlyHint=False,
            destructiveHint=False,
            idempotentHint=False,
            openWorldHint=True,
        ),
    )
    async def garmin_submit_mfa(code: str) -> str:
        """Finish the Garmin Connect sign-in with the MFA security code.

        Call this only after a Garmin tool reported that an MFA code is needed.
        Ask the user for the code Garmin sent by email or SMS; never guess it.

        Args:
            code: The security code from Garmin, as the user typed it
        """
        return await gate.submit_code(code)

    return fastmcp
