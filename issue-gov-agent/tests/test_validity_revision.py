"""验证正文中的仓库身份、基线消歧与本地 Git 解析。"""

import subprocess
import tempfile
import unittest
from pathlib import Path

from common.errors import ProcessingError
from issue_gov.checks.tools.validity.run import Budget
from issue_gov.checks.tools.validity.revision import _baseline, checkout, select_revision


class RevisionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        repo = Path(tmp.name)
        cls.profile = {"source": str(repo), "repository": "demo/runtime"}

        def git(*args):
            return subprocess.check_output(["git", *args], cwd=repo, text=True).strip()

        git("init", "-q")
        git("-c", "user.email=test@example.org", "-c", "user.name=Test",
            "commit", "-qm", "base", "--allow-empty", "--no-gpg-sign")
        cls.commit = git("rev-parse", "HEAD")
        git("tag", "v9.2.1")

    def resolve(self, body):
        with tempfile.TemporaryDirectory() as tmp:
            return checkout({"body": body}, self.profile, Path(tmp)/"repo", Budget())[0]

    def test_structured_fields_win(self):
        for fields in ({"commit": "feed123"}, {"version": "v1"}, {"version": "v1", "commit": "baad123"}):
            self.assertEqual(select_revision({"body": "基线: deadbee", **fields}, self.profile),
                             select_revision(fields, self.profile))

    def test_local_commit_formats(self):
        short = self.commit[:10]
        for body in (
                f"当前有近似示例。在 master（{short}）上尚未找到所需样例。",
                f"在 `demo/runtime`（基线 `upstream/master` `{short}`）的 install.sh 中",
                f"算子源码：plugin `5555555`\n- Runtime 源码复核：`demo/runtime` master `{self.commit}`。\n"
                "https://atomgit.com/other/check/tree/4444444/tests",
                f"runtime master@{short}。Python 3.12。",
                f"- 版本：master（commit {short}，2026-12-10）",
                f"- runtime_commit: `{short}`",
                f"- repository: `demo/runtime`\n- source_commit: `{short}`",
                f"固定 `demo/runtime@{short}` 的 API 说明",
                f"基线为 `{short}`",
                "基线标签：v9.2.1",
        ):
            with self.subTest(body=body):
                self.assertEqual(self.resolve(body), self.commit)

    def test_short_hash_and_same_repository_link(self):
        body = (f"基于 master 的 `{self.commit[:12]}`。\n"
                f"[入口](https://atomgit.com/demo/runtime/blob/{self.commit}/docs/intro.md)")
        self.assertEqual(self.resolve(body), self.commit)

    def test_foreign_or_ambiguous_content_is_not_a_baseline(self):
        for body in (
                "https://atomgit.com/other/runtime/blob/123abcd/src/a.cc",
                "https://atomgit.com/demo/plugin/tree/123abcd",
                "demo/plugin master@123abcd\nplugin_commit: 123abcd",
                "该文件已被 commit 123abcd 删除",
                "固定 other/runtime@123abcd 的公开说明",
                "repository: demo/plugin\nsource_commit: 123abcd",
                "demo/runtime@123abcd 与 demo/runtime@456abcd",
                "示例值：master 123abcd\n<!--\ncommit: 123abcd\n-->\n```\ncommit 123abcd\n```",
                "软件版本：9.3.0\n时间 20261215\n日志 deadbeef",
                "基线 123abcd\ncommit: 123abce",
                f"基线 {self.commit}\n标签：v1.2.3",
                "基线 123abcd 或 234bcde",
                "基线 123abcd~1",
        ):
            with self.subTest(body=body):
                self.assertEqual(select_revision({"body": body}, self.profile)[0], "snapshot")

    def test_missing_object_is_not_an_inferred_commit(self):
        for ref in ("0123456789abcdef0123456789abcdef01234567", "v1.2.3"):
            with self.assertRaises(ProcessingError):
                self.resolve(f"基线：{ref}")


def test_infer_mainline_unless_baseline_shared():
    body = "## 子问题 #1\ncommit: a1b2c3d\n## 子问题 #2\n"
    assert _baseline(body + "另一处", "a/b") is None
    assert _baseline(body + "commit: b3b3b3b", "a/b") is None
    assert _baseline(body + "commit: a1b2c3d", "a/b") == "a1b2c3d"
    kind, args = select_revision({"created_at": "2026-01-01T12:00:00Z"}, {"branch": "main"})
    assert kind == "inferred" and "--first-parent" in args
    assert "--before=2026-01-01T12:00:00+00:00" in args
