"""
YadaCoin Open Source License (YOSL) v1.1

Copyright (c) 2017-2025 Matthew Vogel, Reynold Vogel, Inc.

This software is licensed under YOSL v1.1 – for personal and research use only.
NO commercial use, NO blockchain forks, and NO branding use without permission.

For commercial license inquiries, contact: info@yadacoin.io

Full license terms: see LICENSE.txt in this repository.
"""

import contextlib
import io
import logging
import os
import sys
import unittest
from unittest import mock

from yadacoin.core import console


def _record(level=logging.INFO, msg="hello %s", args=("world",), exc_info=None):
    return logging.LogRecord(
        "yadacoin.tests.console",
        level,
        __file__,
        10,
        msg,
        args,
        exc_info,
    )


def _capture(fn, *args, **kwargs):
    stream = io.StringIO()
    with contextlib.redirect_stderr(stream):
        fn(*args, **kwargs)
    return stream.getvalue()


class ConsoleEnabledTest(unittest.TestCase):
    def test_enabled_by_default(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop(console._ENV_VAR, None)
            self.assertEqual(console.console_enabled(), console._RICH)

    def test_disabled_values(self):
        for value in ("plain", "PLAIN", " off ", "0", "False"):
            with mock.patch.dict(os.environ, {console._ENV_VAR: value}):
                self.assertFalse(console.console_enabled())

    def test_enabled_for_other_values(self):
        with mock.patch.dict(os.environ, {console._ENV_VAR: "fancy"}):
            self.assertTrue(console.console_enabled())


class GetConsoleTest(unittest.TestCase):
    def test_rebuilds_when_stderr_changes(self):
        first, second = io.StringIO(), io.StringIO()
        with contextlib.redirect_stderr(first):
            initial = console.get_console()
            self.assertIs(console.get_console(), initial)
        with contextlib.redirect_stderr(second):
            rebuilt = console.get_console()
        self.assertIsNot(rebuilt, initial)


class ConsolePlainTest(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.dict(os.environ, {console._ENV_VAR: "plain"})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_banner_plain(self):
        out = _capture(console.print_banner, "13.1.0", "testnet")
        self.assertIn("YADACOIN NODE", out)
        self.assertIn("v13.1.0", out)
        self.assertIn("testnet", out)

    def test_banner_plain_defaults_network(self):
        out = _capture(console.print_banner, "13.1.0", "")
        self.assertIn("mainnet", out)

    def test_operator_setup_url(self):
        out = _capture(
            console.operator_setup,
            "http://127.0.0.1:8001/operator/setup?code=abc",
            "/plugins/operator",
        )
        self.assertIn("/operator/setup?code=abc", out)
        self.assertIn("VISIT", out)

    def test_operator_setup_missing(self):
        out = _capture(console.operator_setup, None, "/plugins/operator")
        self.assertIn("OPERATOR SETUP UNAVAILABLE", out)
        self.assertIn("/plugins/operator", out)

    def test_milestone_plain(self):
        out = _capture(
            console.milestone, "NODE ONLINE", [("version", "13.1.0")]
        )
        self.assertIn("NODE ONLINE", out)
        self.assertIn("version=13.1.0", out)


@unittest.skipUnless(console._RICH, "rich is required")
class NodeConsoleHandlerTest(unittest.TestCase):
    def setUp(self):
        self.handler = console.NodeConsoleHandler()

    def _emit(self, record):
        stream = io.StringIO()
        with contextlib.redirect_stderr(stream):
            self.handler.emit(record)
        return stream.getvalue()

    def test_emit_info(self):
        self.assertIn("hello world", self._emit(_record()))

    def test_emit_peer_label(self):
        record = _record(level=logging.WARNING)
        record.peer_label = "satoshi"
        out = self._emit(record)
        self.assertIn("⟨satoshi⟩", out)
        self.assertIn("hello world", out)

    def test_emit_error_message(self):
        self.assertIn("hello world", self._emit(_record(level=logging.ERROR)))

    def test_emit_unknown_level_badge(self):
        logging.addLevelName(25, "NOTICE")
        try:
            out = self._emit(_record(level=25))
        finally:
            logging.addLevelName(25, "Level 25")
        self.assertIn("NOT", out)

    def test_emit_renders_traceback(self):
        try:
            1 / 0
        except ZeroDivisionError:
            record = _record(
                level=logging.ERROR, msg="boom", args=(), exc_info=sys.exc_info()
            )
        out = self._emit(record)
        self.assertIn("ZeroDivisionError", out)
        self.assertIn("Traceback", out)

    def test_emit_failure_calls_handle_error(self):
        record = _record()
        with mock.patch.object(
            console, "get_console", side_effect=RuntimeError("broken console")
        ):
            with mock.patch.object(self.handler, "handleError") as handle_error:
                self.handler.emit(record)
        handle_error.assert_called_once_with(record)


@unittest.skipUnless(console._RICH, "rich is required")
class ConsoleRichTest(unittest.TestCase):
    def test_banner(self):
        out = _capture(console.print_banner, "13.1.0", "mainnet")
        self.assertIn("Y A D A C O I N", out)
        self.assertIn("v13.1.0", out)
        self.assertIn("mainnet", out)

    def test_banner_defaults_network(self):
        self.assertIn("mainnet", _capture(console.print_banner, "13.1.0", ""))

    def test_operator_setup_url(self):
        out = _capture(
            console.operator_setup,
            "http://127.0.0.1:8001/operator/setup?code=abc",
            "/plugins/operator",
        )
        self.assertIn("OPERATOR SETUP", out)
        self.assertIn("/operator/setup?code=abc", out)

    def test_operator_setup_missing(self):
        out = _capture(console.operator_setup, None, "/plugins/operator")
        self.assertIn("OPERATOR SETUP UNAVAILABLE", out)
        self.assertIn("/plugins/operator", out)

    def test_milestone(self):
        out = _capture(
            console.milestone,
            "NODE ONLINE",
            [("version", "13.1.0"), ("network", "mainnet")],
        )
        self.assertIn("NODE ONLINE", out)
        self.assertIn("13.1.0", out)
        self.assertIn("mainnet", out)
