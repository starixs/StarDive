"""One isolated Antigravity ACP session per planner turn."""

import asyncio
import json
import os
import signal
import tempfile
from collections.abc import AsyncIterator, Sequence

from .. import accounts
from . import chatgpt
from .base import Frame, Message, ProviderError, StreamTiming, ToolSpec, label_views

CLI = next(cli for cli in accounts.CLIS if cli.binary == "agy")


def prompt_blocks(messages: list[Message], images: Sequence[Frame]) -> list[dict]:
    blocks = label_views(
        images,
        [{"type": "image", "mimeType": "image/jpeg", "data": frame.b64()} for frame in images],
        type="text",
    )
    instructions = (
        "Plan only. Never use tools. Return only StarDive command lines as plain text, "
        "one per line, without Markdown. Coordinates are screenshot pixels."
    )
    history = "\n\n".join(f"[{m.role}]\n{m.content}" for m in messages if m.content)
    return [{"type": "text", "text": instructions + "\n\n" + history}, *blocks]


class AntigravityProvider:
    supports_images = True
    supports_audio_in = False
    coordinate_space = "pixels"

    def __init__(self, model: str = ""):
        self.model = "" if model == "default" else model
        self.name = f"agy:{self.model or 'default'}"
        self.timing = StreamTiming()

    async def stream(
        self,
        messages: list[Message],
        *,
        images: Sequence[Frame] = (),
        tools: Sequence[ToolSpec] = (),
        max_tokens: int = 800,
    ) -> AsyncIterator[str]:
        self.timing = StreamTiming()
        status = await asyncio.to_thread(accounts.check, CLI)
        if status == accounts.MISSING:
            raise ProviderError("Install Antigravity CLI (agy) and run agy login")
        if status != accounts.SIGNED_IN:
            raise ProviderError("Check agy login --status and sign in with agy login")
        exe = accounts.find(CLI)
        if not exe:
            raise ProviderError("Install Antigravity CLI (agy) and run agy login")
        env = chatgpt.child_env(exe)
        env["AGY_CLI_DISABLE_AUTO_UPDATE"] = "true"
        try:
            async with asyncio.timeout(90):
                with tempfile.TemporaryDirectory() as cwd:
                    proc = await asyncio.create_subprocess_exec(
                        exe,
                        "acp",
                        cwd=cwd,
                        env=env,
                        start_new_session=True,
                        stdin=asyncio.subprocess.PIPE,
                        stdout=asyncio.subprocess.PIPE,
                        stderr=asyncio.subprocess.DEVNULL,
                        limit=4 * 1024 * 1024,
                    )
                    try:
                        reply = await self._plan(proc, cwd, messages, images)
                    finally:
                        try:
                            os.killpg(proc.pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                        await proc.communicate()
        except TimeoutError as exc:
            raise ProviderError("Antigravity CLI timed out") from exc
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            raise ProviderError("Antigravity ACP transport failed") from exc
        self.timing.mark_done()
        yield reply

    async def _plan(self, proc, cwd, messages, images) -> str:
        async def send(payload):
            proc.stdin.write(json.dumps({"jsonrpc": "2.0", **payload}).encode() + b"\n")
            await proc.stdin.drain()

        chunks = []

        async def request(rid, method, params):
            await send({"id": rid, "method": method, "params": params})
            while raw := await proc.stdout.readline():
                msg = json.loads(raw)
                if "method" in msg:
                    if "id" in msg:
                        if msg["method"] == "session/request_permission":
                            await send({"id": msg["id"], "result": {"outcome": {"outcome": "cancelled"}}})
                        else:
                            await send({"id": msg["id"], "error": {"code": -32601, "message": "Unsupported"}})
                        continue
                    if method != "session/prompt" or msg["method"] != "session/update":
                        continue
                    event = msg["params"]
                    if event["sessionId"] != params["sessionId"]:
                        continue
                    update = event["update"]
                    if update["sessionUpdate"] in ("tool_call", "tool_call_update"):
                        raise ProviderError("Antigravity attempted a tool call")
                    if update["sessionUpdate"] == "agent_message_chunk":
                        content = update["content"]
                        if content["type"] == "text":
                            self.timing.mark_token()
                            chunks.append(content["text"])
                    continue
                if msg.get("id") != rid or "error" in msg:
                    raise ProviderError(f"Antigravity {method} failed. Check agy login --status and model selection.")
                return msg["result"]
            raise ProviderError("Antigravity CLI stopped before completing the turn")

        init = await request(1, "initialize", {"protocolVersion": 1, "clientCapabilities": {}})
        if init["protocolVersion"] != 1:
            raise ProviderError("Unsupported Antigravity ACP version")
        if images and not init["agentCapabilities"]["promptCapabilities"].get("image"):
            raise ProviderError("This agy version does not support ACP images")
        session = await request(2, "session/new", {"cwd": cwd, "mcpServers": []})
        self.timing.mark_headers()
        sid = session["sessionId"]
        if not isinstance(sid, str) or not sid:
            raise ProviderError("Invalid Antigravity session")
        if self.model:
            await request(3, "session/set_model", {"sessionId": sid, "modelId": self.model})
        result = await request(4, "session/prompt", {"sessionId": sid, "prompt": prompt_blocks(messages, images)})
        answer = "".join(chunks).strip()
        if result["stopReason"] != "end_turn" or not answer:
            raise ProviderError("Antigravity returned no complete plan")
        return answer
