"""
YadaCoin Open Source License (YOSL) v1.1

Copyright (c) 2017-2025 Matthew Vogel, Reynold Vogel, Inc.

This software is licensed under YOSL v1.1 – for personal and research use only.
NO commercial use, NO blockchain forks, and NO branding use without permission.

For commercial license inquiries, contact: info@yadacoin.io

Full license terms: see LICENSE.txt in this repository.
"""

import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

import yadanodemanager  # noqa: E402


class PluginSnapshotTest(unittest.TestCase):
    def test_manager_does_not_copy_plugins_into_container(self):
        self.assertFalse(
            hasattr(yadanodemanager.YadaNodeManager, "_install_recovered_plugins")
        )

    def test_recovery_without_legacy_image_does_not_touch_docker_cp(self):
        manager = yadanodemanager.YadaNodeManager.__new__(
            yadanodemanager.YadaNodeManager
        )
        manager.repo_path = os.path.abspath(
            os.path.join(os.path.dirname(__file__), "..", "..")
        )
        with mock.patch.object(manager, "_legacy_plugin_image", return_value=None):
            with mock.patch.object(yadanodemanager.subprocess, "run") as run:
                self.assertFalse(manager.recover_legacy_plugins())
        for call in run.call_args_list:
            self.assertNotIn("cp", call.args[0])


class PluginTagSyncTest(unittest.TestCase):
    def setUp(self):
        import shutil
        import tempfile

        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root, True)
        os.makedirs(os.path.join(self.root, "plugins", "explorerapi", ".git"))
        with open(os.path.join(self.root, "plugins.txt"), "w", encoding="utf-8") as f:
            f.write("explorerapi\tgit@github.com:pdxwebdev/explorerapi.git\n")
        self.manager = yadanodemanager.YadaNodeManager.__new__(
            yadanodemanager.YadaNodeManager
        )
        self.manager.repo_path = self.root

    def test_sync_reports_no_change_when_already_on_latest_tag(self):
        with mock.patch.object(
            self.manager, "_latest_plugin_tag", return_value="v1.0.6"
        ):
            with mock.patch.object(
                self.manager, "_current_plugin_tag", return_value="v1.0.6"
            ):
                with mock.patch.object(yadanodemanager.subprocess, "run") as run:
                    self.assertFalse(self.manager.sync_plugin_checkouts())
        commands = [call.args[0] for call in run.call_args_list]
        self.assertFalse(any("checkout" in cmd for cmd in commands))

    def test_sync_reports_change_and_moves_checkout_to_new_tag(self):
        with mock.patch.object(
            self.manager, "_latest_plugin_tag", return_value="v1.0.7"
        ):
            with mock.patch.object(
                self.manager, "_current_plugin_tag", return_value="v1.0.6"
            ):
                with mock.patch.object(
                    yadanodemanager.subprocess,
                    "run",
                    return_value=mock.Mock(returncode=0),
                ) as run:
                    self.assertTrue(self.manager.sync_plugin_checkouts())
        commands = [call.args[0] for call in run.call_args_list]
        checkouts = [cmd for cmd in commands if "checkout" in cmd]
        self.assertEqual(len(checkouts), 1)
        self.assertIn("v1.0.7", checkouts[0])


class GitUpdateGuardTest(unittest.TestCase):
    """A failed checkout must not be reported as an available update.

    Reporting True makes the manager tear down the node, pull the image and
    re-exec itself. If the checkout keeps failing (e.g. an unmerged path) the
    timer resets on every re-exec, so the node is recreated in an endless loop
    and the site goes offline.
    """

    def _manager(self):
        manager = yadanodemanager.YadaNodeManager.__new__(
            yadanodemanager.YadaNodeManager
        )
        manager.repo_path = "/tmp"
        manager.ensure_compose_v2 = mock.MagicMock()
        return manager

    def _run_result(self, code):
        return mock.Mock(returncode=code)

    def test_failed_checkout_returns_false_and_does_not_compose(self):
        manager = self._manager()
        results = [
            self._run_result(0),
            self._run_result(0),
            self._run_result(1),
            self._run_result(0),
        ]
        with mock.patch.object(
            manager, "get_latest_release_tag", return_value="v2.0.0"
        ):
            with mock.patch.object(yadanodemanager.os, "chdir"):
                with mock.patch.object(
                    yadanodemanager.subprocess,
                    "check_output",
                    return_value=b"v1.0.0\n",
                ):
                    with mock.patch.object(
                        yadanodemanager.subprocess,
                        "run",
                        side_effect=results,
                    ):
                        self.assertFalse(manager.git_pull_latest())
        manager.ensure_compose_v2.assert_not_called()

    def test_failed_stash_returns_false(self):
        manager = self._manager()
        results = [self._run_result(0), self._run_result(1)]
        with mock.patch.object(
            manager, "get_latest_release_tag", return_value="v2.0.0"
        ):
            with mock.patch.object(yadanodemanager.os, "chdir"):
                with mock.patch.object(
                    yadanodemanager.subprocess,
                    "check_output",
                    return_value=b"v1.0.0\n",
                ):
                    with mock.patch.object(
                        yadanodemanager.subprocess,
                        "run",
                        side_effect=results,
                    ):
                        self.assertFalse(manager.git_pull_latest())
        manager.ensure_compose_v2.assert_not_called()

    def test_successful_checkout_returns_true(self):
        manager = self._manager()
        results = [
            self._run_result(0),
            self._run_result(0),
            self._run_result(0),
            self._run_result(0),
        ]
        with mock.patch.object(
            manager, "get_latest_release_tag", return_value="v2.0.0"
        ):
            with mock.patch.object(yadanodemanager.os, "chdir"):
                with mock.patch.object(
                    yadanodemanager.subprocess,
                    "check_output",
                    return_value=b"v1.0.0\n",
                ):
                    with mock.patch.object(
                        yadanodemanager.subprocess,
                        "run",
                        side_effect=results,
                    ):
                        self.assertTrue(manager.git_pull_latest())
        manager.ensure_compose_v2.assert_called_once()


if __name__ == "__main__":
    unittest.main(argv=["first-arg-is-ignored"], exit=False)
