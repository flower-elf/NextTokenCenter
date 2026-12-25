# VS Code 渠道的出站身份：UA 与版本头必须来自同一组值。
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP = os.path.join(ROOT, "app")
sys.path.insert(0, APP)
sys.path.insert(0, ROOT)

import wb_identity  # noqa: E402


class DesktopIdentityTest(unittest.TestCase):
    def test_cn_desktop_headers_match_the_5132_client(self):
        headers = wb_identity.build_identity_headers(
            "workbuddy", "cn", "uid-1", "token-1")
        self.assertEqual(headers["X-IDE-Version"], "5.13.2")
        self.assertEqual(headers["X-Agent-Core"], "agent-cli")
        self.assertEqual(headers["X-Feature-Module"], "")
        self.assertEqual(headers["X-Requested-With"], "XMLHttpRequest")
        self.assertEqual(
            headers["User-Agent"],
            "WorkBuddy/5.13.2 WorkBuddy/5.13.2 CLI/2.185.0")
        self.assertNotIn("X-Client-Version", headers)


class VSCodeIdentityTest(unittest.TestCase):
    def test_headers_follow_the_codebuddy_plugin_shape(self):
        headers = wb_identity.build_identity_headers(
            "vscode", "intl", "uid-1", "token-1")
        self.assertEqual(headers["X-IDE-Type"], "VSCode")
        self.assertEqual(headers["X-IDE-Version"], "1.151.1")
        self.assertEqual(headers["X-Product-Version"], "5.1.46889733")
        self.assertEqual(headers["X-Agent-Type"], "main")
        self.assertEqual(headers["X-Agent-Intent"], "craft")
        self.assertEqual(headers["X-Agent-Purpose"], "conversation")
        self.assertEqual(headers["X-Agent-Runtime"], "other")
        self.assertEqual(headers["X-Agent-Core"], "agent-cli")
        self.assertEqual(headers["X-Feature-Module"], "")
        self.assertEqual(headers["X-Requested-With"], "XMLHttpRequest")
        self.assertEqual(headers["X-Env-ID"], "production")
        self.assertEqual(
            headers["User-Agent"],
            "VSCode/1.151.1 CodeBuddy/5.1.46889733 Agent/CBC/%s"
            % wb_identity.DEFAULT_VSCODE_HARNESS_VERSION)


class CliIdentityTest(unittest.TestCase):
    def test_headers_follow_the_codebuddy_cli_shape(self):
        headers = wb_identity.build_identity_headers(
            "cli", "intl", "uid-1", "token-1")
        self.assertEqual(headers["X-IDE-Type"], "CLI")
        self.assertEqual(headers["X-IDE-Version"], "2.191.9")
        self.assertEqual(headers["X-Agent-Type"], "main")
        self.assertEqual(headers["X-Agent-Purpose"], "conversation")
        self.assertEqual(headers["X-Agent-Runtime"], "other")
        self.assertEqual(headers["X-Agent-Core"], "agent-cli")
        self.assertEqual(headers["X-Feature-Module"], "cli_local")
        self.assertEqual(headers["X-Requested-With"], "XMLHttpRequest")
        self.assertEqual(headers["X-Client-Version"], "2.191.9")
        self.assertEqual(headers["X-Client-Platform"], "windows")
        self.assertEqual(headers["X-Client-Product"], "CodeBuddy")
        self.assertEqual(
            headers["User-Agent"],
            "CLI/2.191.9 CodeBuddy/2.191.9")
        # 官方 CLI 会按可用父跨度与 traceFlags 动态取值；下面只固定网关
        # 生成的根跨度形态，不声称与官方逐字节相同。
        trace = headers["X-B3-TraceId"]
        span = headers["X-B3-SpanId"]
        self.assertEqual(headers["X-Trace-ID"], trace)
        self.assertEqual(headers["traceparent"], "00-%s-%s-01" % (trace, span))
        self.assertEqual(headers["b3"], "%s-%s-1" % (trace, span))
        self.assertEqual(headers["X-B3-Sampled"], "1")
        self.assertNotIn("X-B3-ParentSpanId", headers)


class PrivateDataTest(unittest.TestCase):
    # 网关不提供数据用途选项，三种出站身份对个人号与企业号都声明数据私有。
    def test_every_identity_declares_private_data(self):
        for product in wb_identity.VALID_PRODUCTS:
            for realm in ("intl", "cn"):
                for enterprise in ("", "ent-1"):
                    headers = wb_identity.build_identity_headers(
                        product, realm, "uid-1", "token-1",
                        enterprise_id=enterprise)
                    self.assertEqual(headers.get("X-Private-Data"), "true",
                                     (product, realm, enterprise))


if __name__ == "__main__":
    unittest.main(verbosity=2)
