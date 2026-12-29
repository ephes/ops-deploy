"""Suite-wide fixtures.

pyinfra keeps its current state, inventory, config and host in process-global
context managers. ``ContextManager.use()`` restores the previous module only
when the block exits normally, so a test whose deploy raises leaves its
``State`` (sometimes still executing) installed for every later test in the
same process. With pytest-xdist the tests that run before a file differ per
worker and per run, so such a leak turns into an order-dependent failure.
Each test therefore starts from the context it would see when run alone.

The same holds for the process umask: host programs set ``os.umask(0o077)``
in ``main()``, and a test that runs one in-process would leave it for later
tests, whose ``mkdir()`` then creates ``0700`` directories.

Stub executables written with :func:`tests.stubs.install` share one cache
directory per run (see that module).

An HTTP server a test runs in a thread ends within 10 ms of ``shutdown()``:
``serve_forever()`` looks for it every 0.5 s by default, and every test with a
server waited that long in its teardown.

The suite runs with a locale in the environment (``LANG=C`` when none is
set, which is what an unset locale means anyway). Without one, Homebrew's
bash on macOS asks CoreFoundation for the default locale around a temporary
``LC_ALL=C`` in a forked subshell (``$(LC_ALL=C zfs ...)``), and that subshell
now and then dies with SIGSEGV (status 139), so host scripts failed at random
when the suite was started from an environment without ``LANG`` (agent
sessions, launchd). Tests that build a child's environment from scratch and
run such a script pass ``LANG`` along themselves.
"""

from __future__ import annotations

import os
import socketserver
from collections.abc import Iterator

import pytest
from pyinfra.context import ctx_config, ctx_host, ctx_inventory, ctx_state

from tests import stubs

_CONTEXTS = (ctx_state, ctx_inventory, ctx_config, ctx_host)

if not any(os.environ.get(name) for name in ("LC_ALL", "LANG")):
    os.environ["LANG"] = "C"

# The default of ``poll_interval``, its only parameter; a test that passes its own keeps it.
assert socketserver.BaseServer.serve_forever.__defaults__ == (0.5,)
socketserver.BaseServer.serve_forever.__defaults__ = (0.01,)


@pytest.fixture(autouse=True, scope="session")
def _stub_cache(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    # An xdist worker's base temp is a subdirectory of the run's: share the cache across workers.
    base = tmp_path_factory.getbasetemp()
    stubs.use_cache_dir((base.parent if os.environ.get("PYTEST_XDIST_WORKER") else base) / "stub-cache")
    yield
    stubs.use_cache_dir(None)


@pytest.fixture(autouse=True)
def _isolated_process_state() -> Iterator[None]:
    before = [context.get() for context in _CONTEXTS]
    umask = os.umask(0o022)
    os.umask(umask)
    yield
    for context, module in zip(_CONTEXTS, before, strict=True):
        context.set(module)
    os.umask(umask)
