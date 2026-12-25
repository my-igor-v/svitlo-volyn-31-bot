"""One bounded spawn worker per platform. Policy and persistence stay in the parent."""
from concurrent.futures import ThreadPoolExecutor
from multiprocessing import get_context
from time import monotonic

from delivery import DeliveryError, Result, valid_until

PLATFORM_SECONDS = 60


def direct(function, *args, **kwargs):
    return function(*args, **kwargs)


def _serve(pipe):
    with pipe:
        pipe.send("ready")
        while True:
            try:
                job = pipe.recv()
            except EOFError:
                return
            if job is None:
                return
            function, args, kwargs, expiry = job
            valid_until.set(expiry)
            try:
                result = function(*args, **kwargs)
            except DeliveryError as error:
                pipe.send((None, error.reason, error.result, error.retry, error.block))
            except Exception as error:
                pipe.send((None, type(error).__name__, Result.UNKNOWN, 0, None))
            else:
                pipe.send((result,))


class Worker:
    def __init__(self, name, seconds=PLATFORM_SECONDS):
        ctx = get_context("spawn")
        self.pipe, child = ctx.Pipe()
        self.process = ctx.Process(target=_serve, args=(child,), name=name, daemon=True)
        self.deadline = monotonic() + seconds
        self.stopped = False
        self.ready = False
        try:
            self.process.start()
        except BaseException:
            self.pipe.close()
            raise
        finally:
            child.close()

    def __call__(self, function, *args, **kwargs):
        if self.stopped or monotonic() >= self.deadline or not self.process.is_alive():
            raise DeliveryError("worker unavailable or budget exhausted", Result.DEFERRED)
        if not self.ready:
            try:
                if not self.pipe.poll(max(0, self.deadline - monotonic())) or self.pipe.recv() != "ready":
                    raise TimeoutError
            except (EOFError, OSError):
                self.close(force=True)
                raise DeliveryError("worker startup failed", Result.DEFERRED) from None
            self.ready = True
        try:
            self.pipe.send((function, args, kwargs, valid_until.get()))
            if not self.pipe.poll(max(0, self.deadline - monotonic())):
                raise TimeoutError
            reply = self.pipe.recv()
        except (EOFError, OSError) as error:
            self.close(force=True)
            raise DeliveryError(f"worker {type(error).__name__}", Result.UNKNOWN) from None
        if len(reply) > 1:
            _, reason, result, retry, block = reply
            raise DeliveryError(reason, result, retry=retry, block=block)
        return reply[0]

    def close(self, force=False):
        if self.stopped:
            return
        self.stopped = True
        if not force:
            try:
                self.pipe.send(None)
            except OSError:
                pass
            self.process.join(0.3)
        self.pipe.close()
        if self.process.is_alive():
            self.process.terminate()
            self.process.join(0.5)
        if self.process.is_alive():
            self.process.kill()
            self.process.join(1)
        self.process.close()


def run_platforms(names, handle):
    # Each parent thread drives only its own synchronous pipe and ordered policy.
    def drive(name):
        worker = Worker(name)
        try:
            handle(name, worker)
        finally:
            worker.close()

    with ThreadPoolExecutor(max_workers=len(names)) as pool:
        tasks = [pool.submit(drive, name) for name in names]
        for task in tasks:
            task.result()
