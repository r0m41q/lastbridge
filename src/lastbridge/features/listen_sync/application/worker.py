import asyncio
import logging

from lastbridge.shared.errors import StorageError

logger = logging.getLogger(__name__)


def always():
    return True


async def run(service, operation, ready=always):
    recover = False
    while True:
        service.wake.clear()
        try:
            if ready():
                if recover and operation == service.deliver_one:
                    service.repository.recover_delivery()
                if recover and operation == service.love_one:
                    service.repository.recover_loves()
                recover = False
                await operation()
        except StorageError, OSError:
            logger.warning("Listen sync storage unavailable; retrying")
            recover = True
        # Idle polling never blocks playback. Imports additionally persist
        # a two-second gap between operations for each account.
        try:
            await asyncio.wait_for(service.wake.wait(), timeout=1)
        except TimeoutError:
            pass
