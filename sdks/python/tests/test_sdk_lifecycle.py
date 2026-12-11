"""Tests for agentreplay.sdk lifecycle, signal handling, and thread safety."""

import atexit
import os
import signal
import subprocess
import sys
import threading
import types
import unittest
from pathlib import Path
from unittest import mock

SRC_DIR = Path(__file__).resolve().parents[1] / "src"
PKG_DIR = SRC_DIR / "agentreplay"


def _load_sdk_module():
    """Import agentreplay.sdk, avoiding eager __init__ deps in minimal envs."""
    if str(SRC_DIR) not in sys.path:
        sys.path.insert(0, str(SRC_DIR))
    try:
        import agentreplay.sdk as sdk_mod

        return sdk_mod
    except ImportError:
        pkg = types.ModuleType("agentreplay")
        pkg.__path__ = [str(PKG_DIR)]
        sys.modules.setdefault("agentreplay", pkg)
        import agentreplay.sdk as sdk_mod

        return sdk_mod


sdk = _load_sdk_module()


class _DummyClient:
    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.closed = False

    def close(self) -> None:
        self.closed = True


class _DummyBatchingClient:
    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.closed = False
        self._buffer = []
        self._dropped_count = 0
        self._retry_queue = []

    def flush(self) -> int:
        return 0

    def close(self) -> None:
        self.closed = True


def _client_modules_patch():
    client_mod = types.ModuleType("agentreplay.client")
    client_mod.AgentreplayClient = _DummyClient
    batching_mod = types.ModuleType("agentreplay.batching")
    batching_mod.BatchingAgentreplayClient = _DummyBatchingClient
    return mock.patch.dict(
        sys.modules,
        {
            "agentreplay.client": client_mod,
            "agentreplay.batching": batching_mod,
        },
    )


class TestSDKLifecycle(unittest.TestCase):
    def setUp(self) -> None:
        sdk.reset()
        self._orig_sigint = signal.getsignal(signal.SIGINT)
        self._orig_sigterm = signal.getsignal(signal.SIGTERM)

    def tearDown(self) -> None:
        sdk.reset()
        signal.signal(signal.SIGINT, self._orig_sigint)
        signal.signal(signal.SIGTERM, self._orig_sigterm)

    def test_init_registers_atexit_once_across_resets(self) -> None:
        sdk._atexit_registered = False
        with _client_modules_patch(), mock.patch.object(
            atexit, "register"
        ) as mock_register:
            sdk.init(enabled=True)
            sdk.reset()
            sdk.init(enabled=True)
            self.assertEqual(mock_register.call_count, 1)

    def test_shutdown_restores_previous_signal_handlers(self) -> None:
        custom_called = []

        def custom_handler(signum, frame):
            custom_called.append(signum)

        signal.signal(signal.SIGINT, custom_handler)
        with _client_modules_patch():
            sdk.init(enabled=True)
            self.assertIs(signal.getsignal(signal.SIGINT), sdk._signal_handler)
            sdk.shutdown()
            self.assertIs(signal.getsignal(signal.SIGINT), custom_handler)

    def test_sigint_shuts_down_and_chains_to_previous_handler(self) -> None:
        chained = []

        def prev_handler(signum, frame):
            chained.append(signum)

        signal.signal(signal.SIGINT, prev_handler)
        with _client_modules_patch():
            sdk.init(enabled=True)
            sdk._signal_handler(signal.SIGINT, None)

        self.assertFalse(sdk.is_initialized())
        self.assertEqual(chained, [signal.SIGINT])
        self.assertIs(signal.getsignal(signal.SIGINT), prev_handler)

    def test_sigint_default_handler_raises_keyboard_interrupt(self) -> None:
        signal.signal(signal.SIGINT, signal.default_int_handler)
        with _client_modules_patch():
            sdk.init(enabled=True)
            with self.assertRaises(KeyboardInterrupt):
                sdk._signal_handler(signal.SIGINT, None)
        self.assertFalse(sdk.is_initialized())

    def test_sigign_is_respected(self) -> None:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        with _client_modules_patch():
            sdk.init(enabled=True)
            sdk._signal_handler(signal.SIGTERM, None)
        self.assertFalse(sdk.is_initialized())
        self.assertEqual(signal.getsignal(signal.SIGTERM), signal.SIG_IGN)

    def test_init_in_worker_thread_does_not_raise(self) -> None:
        errors = []

        def worker() -> None:
            try:
                with _client_modules_patch():
                    sdk.init(enabled=True)
            except Exception as exc:  # pragma: no cover - failure capture
                errors.append(exc)

        t = threading.Thread(target=worker)
        t.start()
        t.join(timeout=5.0)
        self.assertEqual(errors, [])
        self.assertTrue(sdk.is_initialized())

    def test_signal_handler_does_not_deadlock_when_lock_held(self) -> None:
        signal.signal(signal.SIGINT, signal.default_int_handler)
        with _client_modules_patch():
            sdk.init(enabled=True)
            sdk._lock.acquire()
            try:
                with self.assertRaises(KeyboardInterrupt):
                    sdk._signal_handler(signal.SIGINT, None)
            finally:
                sdk._lock.release()

    def test_sigterm_terminates_real_subprocess(self) -> None:
        script = f"""
import os, signal, sys, time, types
sys.path.insert(0, {str(SRC_DIR)!r})
pkg = types.ModuleType("agentreplay")
pkg.__path__ = [{str(PKG_DIR)!r}]
sys.modules["agentreplay"] = pkg
c = types.ModuleType("agentreplay.client")
c.AgentreplayClient = lambda **kw: types.SimpleNamespace(close=lambda: None)
b = types.ModuleType("agentreplay.batching")
b.BatchingAgentreplayClient = lambda **kw: types.SimpleNamespace(close=lambda: print("FLUSHED", flush=True), flush=lambda: 0)
sys.modules["agentreplay.client"] = c
sys.modules["agentreplay.batching"] = b
import agentreplay.sdk as sdk
sdk.init(enabled=True)
print("READY", flush=True)
time.sleep(10)
"""
        with subprocess.Popen(
            [sys.executable, "-c", script],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        ) as proc:
            try:
                assert proc.stdout is not None
                ready_line = proc.stdout.readline().strip()
                self.assertEqual(ready_line, "READY")
                os.kill(proc.pid, signal.SIGTERM)
                ret = proc.wait(timeout=5.0)
                out = proc.stdout.read()
                self.assertEqual(ret, -signal.SIGTERM)
                self.assertIn("FLUSHED", out)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=2.0)


if __name__ == "__main__":
    unittest.main()
