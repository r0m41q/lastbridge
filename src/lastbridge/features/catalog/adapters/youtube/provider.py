import asyncio
import contextlib
import json
import sys

from lastbridge.shared.errors import CatalogError


class MetadataProvider:
    def __init__(self, timeout=30, playlist_timeout=120):
        self.timeout = timeout
        self.playlist_timeout = playlist_timeout
        self.slots = asyncio.Semaphore(2)
        # Artist pages fan out into album requests. Reserve independent bounded
        # capacity for the foreground radio action so those cannot starve it.
        self.radio_slots = asyncio.Semaphore(2)
        # The artist page's own release lookup must not queue behind that
        # album and search fan-out either, nor behind artist info lookups.
        self.artist_slots = asyncio.Semaphore(2)
        self.playlist_slots = asyncio.Semaphore(1)

    async def exchange(self, process, payload):
        process.stdin.write(json.dumps(payload).encode())
        await process.stdin.drain()
        process.stdin.close()
        output = bytearray()
        while chunk := await process.stdout.read(64 * 1024):
            output.extend(chunk)
            if len(output) > 8 * 1024 * 1024:
                raise CatalogError(0, "Metadata response exceeds size limit")
        await process.wait()
        return output

    async def fetch(self, payload):
        # Admission and execution share one deadline. Feishin requests three
        # search categories concurrently; the third must be allowed to wait
        # for either of the two workers instead of failing after one second.
        loop = asyncio.get_running_loop()
        # Paginated playlists need a separate deadline from foreground search.
        timeout = (
            self.playlist_timeout
            if payload.get("operation") == "playlist"
            else self.timeout
        )
        deadline = loop.time() + timeout
        slots = {
            "radio": self.radio_slots,
            "playlist": self.playlist_slots,
        }.get(payload.get("operation"), self.slots)
        if payload.get("operation") == "artist" and payload.get("releases"):
            slots = self.artist_slots
        try:
            await asyncio.wait_for(slots.acquire(), timeout=timeout)
        except TimeoutError:
            raise CatalogError(
                0, "Metadata provider busy; retry shortly"
            ) from None
        process = None
        try:
            process = await asyncio.create_subprocess_exec(
                sys.executable,
                "-m",
                "lastbridge.features.catalog.adapters.youtube.worker",
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            output = await asyncio.wait_for(
                self.exchange(process, payload),
                timeout=max(0, deadline - loop.time()),
            )
            result = json.loads(output)
            if (
                process.returncode
                or not isinstance(result, dict)
                or "error" in result
                or not isinstance(result.get("data"), dict)
            ):
                raise CatalogError()
            return result["data"]
        except TimeoutError, ValueError, KeyError, OSError:
            raise CatalogError() from None
        finally:
            # A lookup can be cancelled again while draining; the slot must
            # still be returned. asyncio reaps an undrained killed worker.
            try:
                if process is not None:
                    if process.returncode is None:
                        with contextlib.suppress(ProcessLookupError):
                            process.kill()
                    # Drain the killed worker's pipes; wait() alone can
                    # deadlock when unread stdout has paused the transport.
                    await process.communicate()
            finally:
                slots.release()
