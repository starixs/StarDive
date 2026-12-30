"""Owner-gated wire helper for asking the desktop client to quit StarDive itself."""

from __future__ import annotations

from typing import Any

CAP_APP_QUIT = "app.quit"
APP_QUIT_REASON_USER = "user_request"
_ALLOWED_REASONS = frozenset({APP_QUIT_REASON_USER})


def can_quit_self(session: Any) -> bool:
    """Return True iff `session` is an open, owner-verified client advertising `app.quit`."""
    if session is None or getattr(session, "_closed", False):
        return False
    if not (getattr(session, "owner", False) and getattr(session, "owner_proof", None)):
        return False
    caps = getattr(session, "capabilities", None) or ()
    return CAP_APP_QUIT in caps


async def emit_app_quit(session: Any, *, reason: str = APP_QUIT_REASON_USER) -> bool:
    """Emit `app.quit` to an owner-verified desktop client, failing closed otherwise."""
    if not can_quit_self(session) or reason not in _ALLOWED_REASONS:
        return False
    await session.emit("app.quit", reason=reason)
    return True
