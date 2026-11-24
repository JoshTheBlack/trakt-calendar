"""A signed-in viewer's page load is what keeps their watch history current.

THE OWNER'S CADENCE: any page a tracker viewer loads starts a history pass for
them if one is owed — at most hourly per source, decided by app/distrakt/
history_passes.py — and nothing else does: no timer, and so no pass for a viewer
nobody is looking at. Simkl's rules say the same thing of a client (no polling
that no visit started), and Trakt's ask that background activity be
proportionate to what the person is doing.

WHOLE PAGES ONLY. A page is a GET answered 200 with HTML that is not an htmx
fragment (a boosted navigation is a page; any other htmx request is a part of
one already counted); an API call, a picture, a fragment and a refused request
start nothing. And only a page that SIGNED ITS VIEWER IN: the viewer is the one
the page's own access check already read and left on the request
(auth.levels.current_user, cached on `request.state`) — this asks the session
table nothing of its own, and a page that never asked who was looking starts
nothing.

PURE ASGI, NOT `@app.middleware("http")`. Every http-middleware layer is a task
and a stream, a turn of a busy event loop at each hand-over (app/perftrace.py's
`_StackCrossing` measured up to 1.18 s in on a restart); this one is a function
call around `send`. It acts once the inner app has answered, and what it starts
it hands to after_response.later, so it starts after the answer's last byte.
"""
from __future__ import annotations

from . import history_passes


def _header(scope_or_message, name: bytes) -> bytes:
    for key, value in scope_or_message.get("headers") or ():
        if key.lower() == name:
            return value
    return b""


def _fragment(scope) -> bool:
    """An htmx request that is not a boosted navigation: a piece of a page."""
    return (_header(scope, b"hx-request").lower() == b"true"
            and _header(scope, b"hx-boosted").lower() != b"true")


def _a_page(start) -> bool:
    return (start.get("status") == 200
            and _header(start, b"content-type").lower().startswith(b"text/html"))


class HistoryPassTrigger:
    """After a tracker viewer's page has been answered, start the history passes
    they owe (history_passes.start_due) — see the module docstring."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope.get("method") != "GET" or _fragment(scope):
            await self.app(scope, receive, send)
            return
        # The request's state, made here if nothing has yet, so the viewer the
        # page's access check leaves on it is left where this reads it whatever
        # copies of the scope the layers inside make.
        state = scope.setdefault("state", {})
        started: list[dict] = []

        async def sending(message):
            if message["type"] == "http.response.start":
                started.append(message)
            await send(message)

        await self.app(scope, receive, sending)
        if not started or not _a_page(started[0]):
            return
        user = state.get("auth_user") if isinstance(state, dict) else None
        # THE IDENTITY STAYS ASKED HERE though the tracker's gate is its grant
        # alone: a pass reads a linked service, and a viewer with none linked —
        # whose history is what they marked here — has nothing for one to read.
        if user is not None and user.distrakt_approved and user.has_tracker_identity:
            history_passes.start_due(user.user_id)
