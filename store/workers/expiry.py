"""Small bounded batches. Order deadlines persist across crashes and restarts."""

import asyncio
import logging

from store.modules.orders import expire_due


async def run(engine, stop, interval=15):
    while not stop.is_set():
        try:
            if await asyncio.to_thread(expire_due, engine) == 100:
                continue
        except Exception as exc:
            logging.error("Expiry sweep failed (%s)", type(exc).__name__)
        try:
            await asyncio.wait_for(stop.wait(), timeout=interval)
        except asyncio.TimeoutError:
            pass
