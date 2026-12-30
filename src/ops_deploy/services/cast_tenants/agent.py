"""Fetches orders from the management site and reports what became of them.

Only outgoing requests. Two workers take one order each; the management site
hands out one import or export at a time, so one worker is always left for the short
orders. Each order runs in a process of its own (``cast-tenants run``), the same
one an operator starts by hand.

The order a worker has at the moment is also in a file. An agent that was stopped
or crashed goes on with it as soon as it runs again, because the management site
hands it out a second time only after 15 minutes. Every order may run again.
"""

from __future__ import annotations

import fcntl
import json
import os
import queue
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import IO, Any, NoReturn

WORKERS = 2
# How long a worker without an order waits before it asks again. Setting up a site takes about half
# a minute, so a new order may wait this long; every question is a line in two access logs.
POLL_SECONDS = 10
# How often the agent looks whether its workers still run.
WATCH_SECONDS = 5
ERROR_SECONDS = 30
# A job is handed out again after 15 minutes without a step.
RENEW_SECONDS = 300
FINISH_WAITS = (5, 15, 30, 60, 120)
MAX_ANSWER = 64 * 1024
SITE_ID = r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}"
COMMAND = (sys.executable, "-m", "ops_deploy.services.cast_tenants")
RUN = (*COMMAND, "run")
CRASHED = {"success": False, "url": "", "message": "Something went wrong on the server. Please try again."}

Sleep = Callable[[float], None]


class ApiError(Exception):
    """The site did not accept a request; ``status`` is 0 when it did not answer."""

    def __init__(self, message: str, status: int = 0) -> None:
        super().__init__(message)
        self.status = status


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect would carry the token to another address, or a request into our own network."""

    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


class Api:
    def __init__(self, origin: str, token: str) -> None:
        self.origin = origin
        self._token = token
        self._opener = urllib.request.build_opener(NoRedirect)

    def __repr__(self) -> str:
        return f"Api({self.origin!r})"

    def _request(self, method: str, path: str, body: dict[str, Any] | None = None) -> tuple[int, bytes]:
        request = urllib.request.Request(
            f"{self.origin}{path}",
            method=method,
            data=None if body is None else json.dumps(body).encode(),
            headers={
                "Authorization": f"Bearer {self._token}",
                "Content-Type": "application/json",
                "User-Agent": "cast-tenants",
            },
        )
        try:
            with self._opener.open(request, timeout=20) as answer:
                return answer.status, answer.read(MAX_ANSWER + 1)
        except urllib.error.HTTPError as error:
            error.close()
            raise ApiError(f"{method} {path}: status {error.code}", error.code) from None
        except (OSError, ValueError) as error:
            raise ApiError(f"{method} {path}: {type(error).__name__}") from None

    def next_job(self) -> dict[str, Any] | None:
        status, body = self._request("GET", "/agent/jobs/next")
        if status == 204:
            return None
        try:
            job = json.loads(body) if len(body) <= MAX_ANSWER else None
        except ValueError:
            job = None
        if not isinstance(job, dict) or type(job.get("id")) is not int:
            raise ApiError("GET /agent/jobs/next: not a job")
        return job

    def queue(self) -> dict[str, Any]:
        """How the open jobs are doing, for the monitoring."""

        _, body = self._request("GET", "/agent/jobs/status")
        try:
            queue = json.loads(body)
        except ValueError:
            queue = None
        if not isinstance(queue, dict):
            raise ApiError("GET /agent/jobs/status: not a status")
        return queue

    def sites(self, sites: list[dict[str, Any]]) -> dict[str, str]:
        """Report what the host has at which address. Returns the numbers of those that have none yet and are known."""

        _, body = self._request("PUT", "/agent/sites", {"sites": sites})
        try:
            ids = json.loads(body)["ids"]
        except (ValueError, KeyError, TypeError):
            ids = None
        if not isinstance(ids, dict) or not all(re.fullmatch(SITE_ID, str(value)) for value in ids.values()):
            raise ApiError("PUT /agent/sites: not the numbers of sites")
        return ids

    def step(self, job: int, step: dict[str, Any]) -> None:
        self._report("POST", f"/agent/jobs/{job}/steps", step)

    def finish(self, job: int, result: dict[str, Any]) -> None:
        self._report("PUT", f"/agent/jobs/{job}/finish", result)

    def _report(self, method: str, path: str, body: dict[str, Any]) -> None:
        status, _ = self._request(method, path, body)
        if status != 204:  # not the site, but for example a page about maintenance
            raise ApiError(f"{method} {path}: status {status}", status)


def log(message: str) -> None:
    print(f"cast-tenants agent: {message}", file=sys.stderr, flush=True)


def _lines(stream: IO[str], silence: float) -> Iterator[str | None]:
    """The lines of ``stream``, and ``None`` whenever none came for ``silence`` seconds."""

    lines: queue.Queue[str] = queue.Queue()

    def read() -> None:
        for line in stream:
            lines.put(line)
        lines.put("")

    threading.Thread(target=read, daemon=True).start()
    while True:
        try:
            line = lines.get(timeout=silence)
        except queue.Empty:
            yield None
            continue
        if not line:
            return
        yield line


def work(
    api: Api,
    job: dict[str, Any],
    *,
    command: tuple[str, ...] = RUN,
    sleep: Sleep = time.sleep,
    renew: float = RENEW_SECONDS,
) -> None:
    """Carry out one job and report every step and the result."""

    number: int = job["id"]
    log(f"job {number} starts")
    result = CRASHED
    last: dict[str, Any] | None = None
    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as process:
        assert process.stdin is not None
        assert process.stdout is not None
        try:
            process.stdin.write(json.dumps(job))
            process.stdin.close()
            for line in _lines(process.stdout, renew):
                data = last if line is None else _line(line)
                if data is None:
                    continue
                if isinstance(data.get("finish"), dict):
                    result = data["finish"]
                    continue
                last = data
                try:
                    api.step(number, data)
                except ApiError as error:
                    if error.status in {404, 409}:
                        # The job is over for the site, or somebody else's by now.
                        log(f"job {number} given up: {error}")
                        process.terminate()
                        return
                    log(f"job {number}: {error}")
        except BaseException:
            process.terminate()
            raise
    log(f"job {number} {'done' if result['success'] else 'failed'}")
    for wait in (*FINISH_WAITS, None):
        try:
            api.finish(number, result)
            return
        except ApiError as error:
            log(f"job {number}: {error}")
            if wait is None or 400 <= error.status < 500:
                return
            sleep(wait)


def _line(line: str) -> dict[str, Any] | None:
    try:
        data = json.loads(line)
    except ValueError:
        return None  # pyinfra's own output
    return data if isinstance(data, dict) else None


class Desk:
    """The orders the workers have, one file each, locked for as long as the worker lives.

    Every management site has its own directory, because each counts its orders from 1.
    """

    def __init__(self, root: Path, origin: str) -> None:
        self.directory = root / urllib.parse.quote(origin, safe="")

    def orders(self) -> list[int]:
        return sorted(int(path.stem) for path in self.directory.glob("*.json"))

    def _open(self, path: Path, *, new: bool) -> IO[str] | None:
        """The file, locked; nothing if it is not there or another worker has it."""

        with (self.directory / "lock").open("w") as together:
            fcntl.flock(together, fcntl.LOCK_EX)  # so nobody finds a new file before it is locked
            try:
                file = os.fdopen(os.open(path, os.O_RDWR | (os.O_CREAT if new else 0), 0o600), "r+")
            except FileNotFoundError:
                return None
            try:
                fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                file.close()
                return None
            return file

    @contextmanager
    def hold(self, number: int, job: dict[str, Any] | None = None) -> Iterator[dict[str, Any] | None]:
        """Keep a new order, or without ``job`` get back the one that is there; nothing if another worker has it.

        The file goes when the block ends, also with an error. It stays when this worker is stopped or killed.
        """

        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        path = self.directory / f"{number}.json"
        file = self._open(path, new=job is not None)
        if file is None:
            yield None
            return
        with file:
            try:
                if job is None:
                    try:
                        job = json.load(file)
                    except ValueError:
                        log(f"job {number} was not written completely")  # the site hands it out again
                else:
                    file.truncate()
                    json.dump(job, file)
                    file.flush()
                    os.fsync(file.fileno())
                yield job
            except Exception:
                path.unlink(missing_ok=True)
                raise
            path.unlink(missing_ok=True)


def first_step(kind: object) -> str:
    """What an order of this kind begins with, for a sign of life before it does."""

    if kind == "export":
        return "content"
    return "address" if kind in {"remove", "suspend", "erase"} else "account"


def goes_on(api: Api, job: dict[str, Any], *, once: bool = False, sleep: Sleep = time.sleep) -> bool:
    """Tell the site that an interrupted order goes on, which gives it 15 new minutes. False: it is over there.

    Without an answer nothing happens: the site may have given the order to somebody else long ago.
    """

    log(f"job {job['id']} was interrupted")
    first = first_step(job.get("kind"))
    while True:
        try:
            api.step(job["id"], {"name": first, "state": "running"})
        except ApiError as error:
            log(f"job {job['id']}: {error}")
            if error.status in {404, 409}:
                return False
            if once:
                raise SystemExit(1) from None
            sleep(ERROR_SECONDS)
        else:
            return True


def serve_orders(
    api: Api, desk: Desk, *, once: bool = False, sleep: Sleep = time.sleep, work: Callable[..., None] = work
) -> None:
    """Go on with the orders of workers that are gone, then ask for new ones: until the end of time, or with
    ``once`` until there is none."""

    for number in desk.orders():
        with desk.hold(number) as job:
            if job is not None and goes_on(api, job, once=once, sleep=sleep):
                work(api, job)
    trouble = ""
    while True:
        try:
            job = api.next_job()
        except ApiError as error:
            if str(error) != trouble:  # not once per attempt
                log(str(error))
            trouble = str(error)
            if once:
                raise SystemExit(1) from None
            sleep(ERROR_SECONDS)
            continue
        if trouble:
            log("the site answers again")
            trouble = ""
        if job is not None:
            with desk.hold(job["id"], job) as mine:
                if mine is not None:
                    work(api, mine)
        elif once:
            return
        else:
            sleep(POLL_SECONDS)


def serve_side_by_side(command: Sequence[str], workers: int, *, sleep: Sleep = time.sleep) -> NoReturn:
    """Keep ``workers`` processes of ``command`` running until this one is stopped.

    Processes and not threads: a stop ends each of them as if it were the only one, and an order it
    works on stays without a result, so that the next one goes on with it.
    """

    processes: list[subprocess.Popen[bytes]] = []
    try:
        while True:
            for process in [process for process in processes if process.poll() is not None]:
                log(f"a worker ended with status {process.returncode}")
                processes.remove(process)
            while len(processes) < workers:
                processes.append(subprocess.Popen(command))
            sleep(WATCH_SECONDS)
    finally:
        for process in processes:
            process.terminate()
        for process in processes:
            process.wait()
