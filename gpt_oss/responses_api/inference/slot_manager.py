import asyncio
from contextlib import asynccontextmanager


class SlotManager:
    def __init__(self, slot_ids=(0,)):
        self._locks = {
            slot_id: asyncio.Lock()
            for slot_id in slot_ids
        }

    @asynccontextmanager
    async def acquire(self, slot_id=0):
        lock = self._locks[slot_id]

        async with lock:
            yield slot_id