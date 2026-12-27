"""规范性通过后分类，仅文档反馈进入验证。"""

import json
import unittest
from unittest.mock import Mock, patch

from common.errors import ProcessingError
from issue_gov.analysis import run_checks
from issue_gov.checks.tools.validity import run
from issue_gov.checks.tools.validity.comment import format_comment
from issue_gov.checks.tools.validity.run import Budget, analyze, classify, repository_context

MODEL = "issue_gov.checks.tools.validity.run.invoke_model"
BODY = "请问如何安装？"
ANSWER = {"type": "question", "reason": "询问安装方法"}
INPUT = dict(title="标题", body=BODY)
AUTH = dict(agent_api_key="k", model="m", base_url="u")


def pipeline(summary):
    prior = {"summary": summary, "comment": "原评论", "publish_comment": False,
             "maintainer_suggestion": None}
    with patch("issue_gov.checks.tools.compliance.run.analyze_issue", return_value=prior):
        return run_checks("[Bug]", BODY, [], "dummy", repository="example/demo", number=1,
                          checks=[{"kind": "compliance"}, {"kind": "validity"}])


class ValidityTests(unittest.TestCase):

    def test_all_types_and_classification_only(self):
        types = {"bug", "enhancement", "installation", "spam", "question", "documentation"}
        self.assertEqual(set(run.TYPE_LABELS), types)
        for kind in types:
            with self.subTest(kind=kind), patch(MODEL, return_value=dict(type=kind, reason="分类理由",
                    verdict="invalid", action={"type": "close"})) as model, \
                    patch.object(run, "verify_document", side_effect=AssertionError):
                result = analyze(INPUT, None if kind == "documentation" else {}, **AUTH)
                self.assertEqual(result, {"type": kind, "reason": "分类理由"})
                self.assertIn(kind, model.call_args.args[0])
                self.assertEqual(format_comment(result), "")
                model.assert_called_once()

    def test_classification_retry_cannot_overrun_budget(self):
        with patch.object(run, "monotonic", return_value=0) as clock:
            def timeout(*args, **kwargs):
                clock.return_value += kwargs["timeout"]
                raise ProcessingError("超时", failure="timeout")

            with patch(MODEL, side_effect=timeout) as invoke:
                result = analyze(INPUT, {}, **AUTH)
            self.assertEqual(invoke.call_count, 1)
            self.assertEqual(clock.return_value, 520)
            self.assertEqual(result["status"], "blocked")
            self.assertEqual(format_comment(result), "")

    def test_one_retry_shared_across_stages(self):
        budget = Budget()
        with patch(MODEL, side_effect=[ProcessingError("鉴权", failure="auth"), ANSWER]) as model:
            self.assertEqual(analyze(INPUT, {}, **AUTH, budget=budget, agent_api_keys=("one", "two")), ANSWER)
        self.assertEqual([item.args[2] for item in model.call_args_list], ["one", "two"])
        self.assertEqual([event["outcome"] for event in budget.events], ["auth", "ok"])
        self.assertNotIn("two", str(budget.events))
        verify = Mock(side_effect=ProcessingError("无效", failure="invalid_output"))
        with self.assertRaises(ProcessingError):
            budget.model("document_agent", verify, "one", ("one", "two"), 1)
        verify.assert_called_once()
        self.assertEqual(verify.call_args.args[0], "two")
        self.assertEqual(budget.calls, 3)

    def test_reservation_failure_stops_the_worker(self):
        def stale(*args):
            raise ProcessingError("任务所有权已变化")
        with patch(MODEL, side_effect=AssertionError), self.assertRaises(run.ReservationError):
            analyze(INPUT, {}, budget=Budget(reserve=stale), **AUTH)

    def test_no_classification_when_only_reserved_call_remains(self):
        with patch(MODEL, side_effect=AssertionError):
            result = analyze(INPUT, {}, budget=Budget(calls=2), **AUTH)
        self.assertEqual(result["status"], "blocked")

    def test_empty_issue_needs_no_model(self):
        budget = Budget()
        with patch(MODEL, side_effect=AssertionError):
            result = analyze({"title": "", "body": ""}, {}, budget=budget, **AUTH)
        self.assertEqual(result["type"], "spam")
        self.assertEqual(budget.calls, 0)

    def test_malformed_issue_rejected_before_classification(self):
        for issue in ({"title": "", "body": 123}, {"title": "标题", "assessment": []}, {}):
            with self.subTest(issue=issue), patch(MODEL, side_effect=AssertionError), self.assertRaises(ValueError):
                analyze(issue, None, **AUTH)

    @patch(MODEL)
    def test_confirmed_or_recommended_template_is_context_only(self, invoke):
        invoke.return_value = ANSWER
        for fit in ("correct", "wrong"):
            with self.subTest(fit=fit):
                assessment = {"template_fit": fit, "template": "使用求助", "fields": ["private"]}
                result = pipeline({"status": "pass", "assessment": assessment,
                                   "assessment_snapshot": {"title": "[Bug]"}, "label_verdict": "passed"})
                payload = json.loads(invoke.call_args.args[1])
                self.assertEqual(payload["compliance"], {"template": "使用求助", "template_fit": fit})
                summary = result["summary"]
                self.assertEqual(payload["repository"]["name"], "example/demo")
                self.assertEqual(summary["validity"], {"type": "question", "reason": "询问安装方法"})
                self.assertEqual(summary["assessment"], assessment)
                self.assertEqual(summary["assessment_snapshot"], {"title": "[Bug]"})
                self.assertEqual(summary["label_verdict"], "passed")
                self.assertFalse(result["publish_comment"])

    @patch(MODEL)
    def test_remove_only_confirmed_template_prefix(self, invoke):
        invoke.return_value = ANSWER
        for fit, title, expected in (
            ("correct", "[Question|咨询]: [A5] 报错", "[A5] 报错"),
            ("correct", "[A5] 报错", "[A5] 报错"),
            ("wrong", "[Question|咨询]: 报错", "[Question|咨询]: 报错"),
        ):
            classify(title, BODY, agent_api_key="k", model="m", base_url="u",
                     assessment={"template_fit": fit, "template": "Question|咨询"})
            self.assertEqual(json.loads(invoke.call_args.args[1])["title"], expected)

    @patch(MODEL)
    def test_no_template_and_no_conflict_still_classified(self, invoke):
        invoke.return_value = ANSWER
        result = pipeline({"status": "no_match", "recommendation_status": "not_applicable",
                           "assessment": {"template_fit": "not_applicable", "template": None}})
        self.assertEqual(result["summary"]["validity"]["type"], "question")

    @patch(MODEL)
    def test_failed_compliance_skips_model_even_if_recommended(self, invoke):
        result = pipeline({"status": "no_match", "label_verdict": "failed",
                           "assessment": {"template_fit": "wrong", "template": "使用求助"}})
        self.assertEqual(result["summary"]["validity"]["status"], "skipped_compliance")
        invoke.assert_not_called()

    def test_repo_context_does_not_expose_docker_configuration(self):
        profile = {"repository": "fake", "description": "维护通信组件", "install": "private", "image": "hidden"}
        self.assertEqual(repository_context("demo/r", profile), {"name": "demo/r", "description": "维护通信组件"})
        self.assertEqual(repository_context("other/repo", {})["description"], "")
        with self.assertRaises(ValueError):
            repository_context("demo/r", {"description": []})

    @patch(MODEL)
    def test_rejects_invalid_type_or_reason(self, invoke):
        for changes in ({"type": "使用求助"}, {"type": ["bug", "installation"]}, {"reason": " "}, {"reason": None}):
            invoke.return_value = {**ANSWER, **changes}
            with self.subTest(changes=changes), self.assertRaises(ProcessingError) as err:
                classify("标题", BODY, agent_api_key="dummy", model="m", base_url="url")
            self.assertEqual(err.exception.failure, "invalid_output")
