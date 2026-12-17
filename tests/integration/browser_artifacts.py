"""Pytest plugin and helpers for capturing Playwright failure artifacts."""

import functools
import importlib
import importlib.util
import os
import re
import time
from pathlib import Path

import pytest

ENV_ARTIFACTS = "YADA_BROWSER_ARTIFACTS"
ENV_TRACE = "YADA_BROWSER_TRACE"
TRACE_DISABLED = {"0", "false", "no", "off"}

_pages = []
_contexts = []
_traced = []
_patched = False
_captured = False


def artifacts_dir():
    raw = os.environ.get(ENV_ARTIFACTS)
    if not raw:
        return None
    return Path(raw)


def _safe_name(value):
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "-", str(value))
    return cleaned.strip("-") or "browser"


def _test_nodeid():
    raw = os.environ.get("PYTEST_CURRENT_TEST", "")
    nodeid = raw.split(" (", 1)[0]
    return nodeid or "browser"


def _artifact_path(kind, suffix):
    directory = artifacts_dir()
    if directory is None:
        return None
    directory.mkdir(parents=True, exist_ok=True)
    stamp = int(time.time() * 1000)
    name = f"{_safe_name(_test_nodeid())}-{kind}-{stamp}{suffix}"
    return directory / name


def reset():
    global _captured
    _pages.clear()
    _contexts.clear()
    _traced.clear()
    _captured = False


def _trace_enabled():
    return os.environ.get(ENV_TRACE, "1").lower() not in TRACE_DISABLED


def _start_trace(context):
    if context is None or not _trace_enabled() or artifacts_dir() is None:
        return
    if any(item is context for item in _traced):
        return
    try:
        context.tracing.start(screenshots=True, snapshots=True, sources=True)
    except Exception:
        return
    _traced.append(context)


def track_context(context):
    if context is None:
        return
    if not any(item is context for item in _contexts):
        _contexts.append(context)
    _start_trace(context)


def track_page(page):
    if page is None:
        return
    if not any(item is page for item in _pages):
        _pages.append(page)
    track_context(getattr(page, "context", None))


def _page_closed(page):
    try:
        return bool(page.is_closed())
    except Exception:
        return False


def capture_failure():
    global _captured
    if _captured:
        return []
    directory = artifacts_dir()
    if directory is None:
        return []
    _captured = True
    collected = []
    open_pages = [page for page in _pages if not _page_closed(page)]
    if open_pages:
        path = _artifact_path("failure", ".png")
        try:
            open_pages[-1].screenshot(path=str(path), full_page=True)
            if path.exists():
                collected.append(str(path))
        except Exception:
            pass
    for index, context in enumerate(list(_traced)):
        suffix = "trace" if index == 0 else f"trace-{index}"
        path = _artifact_path(suffix, ".zip")
        try:
            context.tracing.stop(path=str(path))
            if path.exists():
                collected.append(str(path))
        except Exception:
            pass
        finally:
            _traced.remove(context)
    return collected


def discard_traces():
    for context in list(_traced):
        try:
            context.tracing.stop()
        except Exception:
            pass
        finally:
            _traced.remove(context)


def _patch_new_page(cls):
    original = getattr(cls, "new_page", None)
    if original is None:
        return

    @functools.wraps(original)
    def new_page(self, *args, **kwargs):
        page = original(self, *args, **kwargs)
        try:
            track_page(page)
        except Exception:
            pass
        return page

    try:
        cls.new_page = new_page
    except Exception:
        pass


def _patch_exit(cls):
    if cls is None:
        return
    original = getattr(cls, "__exit__", None)
    if original is None:
        return

    @functools.wraps(original)
    def __exit__(self, *args):
        exc_type = args[0] if args else None
        if exc_type is not None:
            name = getattr(exc_type, "__name__", "")
            if name not in ("Skipped", "Exit"):
                try:
                    capture_failure()
                except Exception:
                    pass
        else:
            try:
                discard_traces()
            except Exception:
                pass
        return original(self, *args)

    try:
        cls.__exit__ = __exit__
    except Exception:
        pass


def install():
    global _patched
    if _patched or artifacts_dir() is None:
        return
    if importlib.util.find_spec("playwright") is None:
        return
    try:
        sync_api = importlib.import_module("playwright.sync_api")
        browser_cls = getattr(sync_api, "Browser", None)
        context_cls = getattr(sync_api, "BrowserContext", None)
        manager_cls = getattr(sync_api, "PlaywrightContextManager", None)
        if manager_cls is None:
            module = importlib.import_module("playwright.sync_api._context_manager")
            manager_cls = getattr(module, "PlaywrightContextManager", None)
    except Exception:
        return
    if browser_cls is None or context_cls is None:
        return
    _patch_new_page(browser_cls)
    _patch_new_page(context_cls)
    _patch_exit(manager_cls)
    _patched = True


def pytest_configure(config):
    try:
        install()
    except Exception:
        pass


def pytest_runtest_setup(item):
    reset()


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    report = outcome.get_result()
    if report.failed and report.when in ("setup", "call"):
        try:
            capture_failure()
        except Exception:
            pass
