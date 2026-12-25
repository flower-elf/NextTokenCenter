"""测发布工程契约（M6 F1-F3）：workflows、Dockerfile、compose 文件保持发布纪律，覆盖 checksums.txt 资产、镜像名一致、tag 与源码版本一致、基础镜像摘要、healthcheck、PUID/PGID，并清除冲突标记残留。

运行：python _test_release_engineering.py
"""
import os
import re
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def read(*parts):
    with open(os.path.join(ROOT, *parts), encoding="utf-8") as fh:
        return fh.read()


class VersionStringTests(unittest.TestCase):
    def test_running_version_comes_from_the_handler_string(self):
        sys.path.insert(0, os.path.join(ROOT, "app"))
        import wb_proxy
        self.assertEqual(wb_proxy.Handler.server_version,
                         "NextTokenCenter/" + wb_proxy.VERSION)
        self.assertEqual(wb_proxy.running_version(), wb_proxy.VERSION)
        self.assertEqual(wb_proxy.runtime_settings_view().get("version"),
                         wb_proxy.VERSION)


class WorkflowTests(unittest.TestCase):
    def test_tests_workflow_asserts_tag_against_source(self):
        text = read(".github", "workflows", "tests.yml")
        self.assertIn('tags: ["v*"]', text)
        self.assertIn("version-assert", text)
        self.assertIn("refs/tags/v", text)
        self.assertIn("GITHUB_REF_NAME", text)
        self.assertIn("server_version", text)
        # 工作流提取的必须是发布测试校验的同一个源码常量，
        # 否则 CI 通过也没有意义。
        self.assertIn("VERSION", text)

    def test_the_release_pipeline_really_writes_checksums(self):
        """checksums.txt 由发版流水线生成：断言执行的命令，不认文件里出现过这个字符串。"""
        text = read(".github", "workflows", "package.yml")
        runs = [line.strip() for line in text.splitlines()
                if "release/release_tools.py checksums" in line]
        self.assertEqual(runs, [
            "run: python release/release_tools.py checksums "
            "--out dist/checksums.txt dist/*.zip"])
        self.assertIn(
            'gh release upload "$TAG" dist/*.zip dist/checksums.txt --clobber', text)

    def test_no_workflow_waits_for_release_events(self):
        """仓库令牌创建的 Release 不会触发其他工作流，release 触发器永远不会执行。"""
        folder = os.path.join(ROOT, ".github", "workflows")
        names = sorted(n for n in os.listdir(folder) if n.endswith((".yml", ".yaml")))
        self.assertTrue(names)
        for name in names:
            self.assertNotIn("types: [published]",
                             read(".github", "workflows", name), name)


def repository_slug():
    """发布流水线与部署文件共用的仓库 slug，取自 README 的 Release 链接。"""
    slugs = set(re.findall(
        r"https://github\.com/([\w.-]+/[\w.-]+)/releases", read("README.md")))
    if len(slugs) != 1:
        raise AssertionError("README 里的 Release 链接不是唯一仓库：%r" % sorted(slugs))
    return slugs.pop()


class DockerTests(unittest.TestCase):
    def test_healthcheck_probes_the_listener(self):
        text = read("Dockerfile")
        self.assertIn("HEALTHCHECK", text)
        self.assertTrue("/health" in text or "socket.create_connection" in text)

    def test_compose_supports_puid_pgid(self):
        text = read("docker-compose.yml")
        self.assertIn("${PUID:-", text)
        self.assertIn("${PGID:-", text)

    def test_compose_pulls_the_image_the_pipeline_publishes(self):
        # CI 推 ghcr.io/<仓库 slug 小写>；compose 拉别的名字会静默停在旧镜像上。
        image = "ghcr.io/" + repository_slug().lower()
        compose = read("docker-compose.yml")
        self.assertEqual(re.findall(r"^\s+image:\s*(\S+)", compose, re.M),
                         [image + ":latest"])
        publish = read(".github", "workflows", "docker-publish.yml")
        self.assertIn("images: ghcr.io/${{ github.repository }}", publish)
        self.assertNotIn("DOCKERHUB", publish)

    def test_quick_deploy_writes_the_same_image(self):
        slug = repository_slug()
        deploy = read("quick-deploy.sh")
        self.assertIn("image: ghcr.io/%s:latest" % slug.lower(), deploy)
        self.assertIn("https://raw.githubusercontent.com/%s/main/quick-deploy.sh" % slug,
                      deploy)

    def test_base_image_is_pinned_to_a_digest(self):
        bases = re.findall(r"^FROM\s+(\S+)", read("Dockerfile"), re.M)
        self.assertEqual(len(bases), 1, bases)
        self.assertRegex(bases[0], r"^python:3\.12-alpine@sha256:[0-9a-f]{64}$")


class RepoHygieneTests(unittest.TestCase):
    """解冲突没解干净的残留（冲突标记）不许留在仓库里。

    main 上已经发生过三次：#131 专门清过一次 dashboard 的残留，README 又在
    #243/#245 那批合并里被提交进 12~15 行冲突标记。没有测试盯它的时候，
    Python 文件是直接 SyntaxError，HTML/JS 则是静默坏掉；回滚检查（revert
    guard）还会把「合并时顺手整理掉这些行」算成弄丢 main 的改动（见 #245）。
    """

    MARKER = re.compile(r"^(<{7}|>{7}|\|{7})(\s|$)")

    # 运行时数据与打包产物（.gitignore 里那些）：它们不是源码，不该被扫。
    SKIP_DIRS = (".git", "__pycache__", "node_modules", "accounts", "usage",
                 "logs", "suite-logs", "dist", "python", ".test-artifacts")

    def test_no_conflict_markers_in_the_tree(self):
        offenders = []
        for base, dirs, files in os.walk(ROOT):
            dirs[:] = [d for d in dirs if d not in self.SKIP_DIRS]
            for name in files:
                path = os.path.join(base, name)
                try:
                    if os.path.getsize(path) > 4 * 1024 * 1024:
                        continue
                    with open(path, "rb") as fh:
                        raw = fh.read()
                except OSError:
                    continue
                try:
                    text = raw.decode("utf-8")
                except UnicodeDecodeError:
                    continue                    # 二进制，跳过
                for line in text.splitlines():
                    if self.MARKER.match(line):
                        offenders.append("%s: %s"
                                         % (os.path.relpath(path, ROOT), line[:60]))
                        break
        self.assertEqual(
            offenders, [],
            "冲突标记残留（解冲突没解干净，两边都要留）：\n" + "\n".join(offenders))


if __name__ == "__main__":
    unittest.main()
