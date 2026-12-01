"""Stop a request's work when its client goes away."""

import asyncio

from starlette.requests import ClientDisconnect


async def disconnected(receive):
    """Return once the client has disconnected."""
    # A GET request's empty body may still be unread; skip it.
    while (await receive())["type"] != "http.disconnect":
        pass


async def unless_disconnected(receive, work):
    """Await the coroutine work unless the client disconnects first.

    On a disconnect, work is cancelled and has finished before
    ClientDisconnect is raised. Read the request body before calling this:
    the watcher takes every message from receive.
    """
    # Work runs as a child task: cancelling the request's own task would
    # interfere with the middleware's anyio scopes.
    handler = asyncio.create_task(work)
    watcher = asyncio.create_task(disconnected(receive))
    try:
        await asyncio.wait(
            (handler, watcher), return_when=asyncio.FIRST_COMPLETED
        )
        if handler.done():
            return handler.result()
        # A failure to read receive is an error, not a disconnect.
        watcher.result()
        handler.cancel()
        # asyncio.wait returns without raising the handler's cancellation.
        await asyncio.wait((handler,))
        if not handler.cancelled():
            # Retrieve an error raised while stopping, so asyncio does not
            # log it as never retrieved. The client is gone either way.
            handler.exception()
        raise ClientDisconnect()
    finally:
        # Also reached when the request's own task is cancelled.
        watcher.cancel()
        handler.cancel()
