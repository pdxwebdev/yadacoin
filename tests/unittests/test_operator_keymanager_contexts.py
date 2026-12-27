import asyncio
import json
import sys
import types
import unittest
from unittest.mock import AsyncMock, patch

import tornado
from tornado import testing
from tornado.web import Application

from plugins.financialplanner.tests.test_store_service import FakeDB
from yadacoin.core.config import Config
from yadacoin.http.base import BaseHandler


class OperatorKeymanagerContextsHttpTest(testing.AsyncHTTPTestCase):
    def get_new_ioloop(self):
        return tornado.ioloop.IOLoop()

    def get_app(self):
        from plugins.operator.handlers import OperatorKeymanagerContextsHandler

        c = Config()
        self.db = FakeDB()
        c.mongo = types.SimpleNamespace(async_db=self.db, async_site_db=self.db)
        c.setup_required = False
        c.operator_onboarding = "done"
        c.operator_access_code = "code"
        c.username = "alice.example"
        c.address = "1AliceAddress"
        c.keymanager_context_allowlist = ["fallback"]
        self.config = c
        return Application(
            [(r"/operator/api/keymanager/contexts", OperatorKeymanagerContextsHandler)],
            app_title="YadaCoin Test",
            yadacoin_vars={},
            cookie_secret="test_secret_key_for_testing_only",
        )

    def tearDown(self):
        super().tearDown()
        asyncio.set_event_loop(None)
        sys.modules.pop("plugins.operator.handlers", None)

    def test_requires_operator_session(self):
        with patch.object(
            BaseHandler, "wallet_is_unlocked", new=AsyncMock(return_value=False)
        ):
            resp = self.fetch("/operator/api/keymanager/contexts")
        self.assertEqual(resp.code, 401)

    def test_get_and_post_allowlist(self):
        with patch.object(
            BaseHandler, "wallet_is_unlocked", new=AsyncMock(return_value=True)
        ):
            initial = self.fetch("/operator/api/keymanager/contexts")
            self.assertEqual(initial.code, 200)
            self.assertEqual(json.loads(initial.body)["context_allowlist"], ["fallback"])

            saved = self.fetch(
                "/operator/api/keymanager/contexts",
                method="POST",
                body=json.dumps({"context_allowlist": ["docs", "app-1", "docs"]}),
            )
            self.assertEqual(saved.code, 200)
            self.assertEqual(
                json.loads(saved.body)["context_allowlist"], ["app-1", "docs"]
            )

            # Mongo settings win over a stale config-file fallback.
            self.config.keymanager_context_allowlist = ["fallback"]
            after = self.fetch("/operator/api/keymanager/contexts")
            self.assertEqual(json.loads(after.body)["context_allowlist"], ["app-1", "docs"])

            cleared = self.fetch(
                "/operator/api/keymanager/contexts",
                method="POST",
                body=json.dumps({"context_allowlist": []}),
            )
            self.assertEqual(cleared.code, 200)
            self.assertEqual(json.loads(cleared.body)["context_allowlist"], [])
            self.assertTrue(json.loads(cleared.body)["empty_denies_all"])


if __name__ == "__main__":
    unittest.main()
