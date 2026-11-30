"""Run one bounded network read in an event loop of its own, so a deadline can cancel it outright."""
import asyncio
from concurrent.futures import Future, ThreadPoolExecutor
import threading


class DaemonExecutor(ThreadPoolExecutor):
    """The loop's default executor, where name resolution runs. Each call gets a daemon thread of its own,
    so a stalled resolver never delays interpreter exit, and closing the loop never waits for one.
    asyncio accepts only a ThreadPoolExecutor here; none of its pooled threads are used."""

    def submit(self, fn, /, *args, **kwargs):
        future = Future()

        def run():
            if not future.set_running_or_notify_cancel():
                return
            try:
                future.set_result(fn(*args, **kwargs))
            except BaseException as error:  # Handed to the awaiting coroutine.
                future.set_exception(error)

        threading.Thread(target=run, daemon=True).start()
        return future

    def shutdown(self, wait=True, *, cancel_futures=False):
        pass  # There is no pool to wait for.


def run_bounded(coroutine):
    """Run one coroutine in a loop of its own and close the loop without waiting for its executor."""
    loop = asyncio.new_event_loop()
    loop.set_default_executor(DaemonExecutor(max_workers=1))
    try:
        return loop.run_until_complete(coroutine)
    finally:
        try:
            loop.run_until_complete(loop.shutdown_asyncgens())
        finally:
            loop.close()
