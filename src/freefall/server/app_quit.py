"""Owner-gated wire helper for asking the desktop client to quit StarDive itself."""

from __future__ import annotations

from typing import Any

CAP_APP_QUIT = "app.quit"
APP_QUIT_REASON_USER = "user_request"
_ALLOWED_REASONS = frozenset({APP_QUIT_REASON_USER})


def can_quit_self(session: Any) -> bool:
    """Return True iff `session` is an open, remote-connected, owner-verified client advertising `app.quit`."""
    if session is None or getattr(session, "_closed", False) or getattr(session, "local", False):
        return False
    if hasattr(session, "ws") and session.ws is None:
        return False
    proof = getattr(session, "owner_proof", None)
    if getattr(session, "owner", False) is not True or not isinstance(proof, str) or not proof.strip():
        return False
    caps = getattr(session, "capabilities", None)
    if isinstance(caps, (str, bytes)) or not isinstance(caps, (set, frozenset, list, tuple)):
        return False
    return CAP_APP_QUIT in caps


async def emit_app_quit(session: Any, *, reason: str = APP_QUIT_REASON_USER) -> bool:
    """Emit `app.quit` to an owner-verified desktop client, failing closed otherwise."""
    if getattr(session, "stopping", False) or not can_quit_self(session):
        return False
    if not isinstance(reason, str) or reason not in _ALLOWED_REASONS:
        return False
    await session.emit("app.quit", reason=reason)
    return True
