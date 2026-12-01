"""Regression checks for valid API connections with rejected analysis replies."""
import copy
import json
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import analyze_order
import orders_web
import test_submission_checks


class AnalysisQualityChecks(unittest.TestCase):
    def reply(self):
        data = test_submission_checks.SubmissionChecks().valid_result()
        data["fields"]["missing_data"] = ["Срок не указан"]
        return data

    def test_incomplete_reply_becomes_manual_review_without_another_api_request(self):
        reply = self.reply()
        with patch("openai.OpenAI") as constructor:
            call = constructor.return_value.chat.completions.create
            call.return_value = SimpleNamespace(choices=[SimpleNamespace(
                message=SimpleNamespace(content=json.dumps(reply)))])
            result = analyze_order._analyze_with(
                {"provider": "openai", "model": "mock", "api_key": "temporary-demo-credential",
                 "base_url": "https://unused.invalid/v1"}, "Нужен лендинг")
        self.assertEqual(call.call_count, 1)
        self.assertTrue(result["escalate"])
        self.assertEqual(result["next_action"], "human_review")
        self.assertEqual(result["fields"], reply["fields"])
        self.assertEqual(result["review_policy"]["model_next_action"], "review_order")
        self.assertFalse(result["review_policy"]["model_escalate"])

    def test_fabricated_evidence_is_still_rejected(self):
        reply = self.reply()
        reply["fields"]["requirements"] = [{"id": "REQ-1", "description": "CRM",
            "evidence": "Нужна интеграция CRM", "status": "required"}]
        with self.assertRaisesRegex(ValueError, "Цитата"):
            analyze_order.validate(analyze_order.enforce_review_policy(
                analyze_order.restore_source_quotes(reply, "Нужен лендинг")), "Нужен лендинг")

    def test_html_and_line_breaks_restore_the_exact_original_quote(self):
        source = "Кнопка &#x27;действия&#x27;\n\nведёт в мессенджер."
        reply = self.reply()
        reply["fields"]["requirements"] = [{"id": "REQ-1", "description": "Кнопка в мессенджер",
            "status": "required", "evidence": "Кнопка 'действия' ведёт в мессенджер."}]
        result = analyze_order.restore_source_quotes(reply, source)
        self.assertEqual(result["fields"]["requirements"][0]["evidence"], source)
        self.assertEqual(result["source_quote_restorations"], ["REQ-1"])
        analyze_order.validate(analyze_order.enforce_review_policy(result), source)

    def test_quote_restoration_does_not_change_words_numbers_or_punctuation(self):
        source = "Бюджет 5-7 тысяч, срок 10 дней."
        for quote in ("Бюджет 50-70 тысяч", "срок 1 день", "Бюджет 5–7 тысяч"):
            with self.subTest(quote=quote):
                data = self.reply()
                data["fields"]["requirements"] = [{"id": "REQ-1", "description": "Условие",
                    "status": "required", "evidence": quote}]
                result = analyze_order.restore_source_quotes(data, source)
                self.assertEqual(result["fields"]["requirements"][0]["evidence"], quote)
                with self.assertRaisesRegex(ValueError, "Цитата"):
                    analyze_order.validate(analyze_order.enforce_review_policy(result), source)

    def test_personal_assessment_quote_is_restored_with_the_same_rules(self):
        source = "Нужен&nbsp;лендинг"
        data = self.reply()
        data["fit_assessment"] = {"recommendation": "clarify", "reason": "Нужны условия",
                                  "evidence": "Нужен лендинг", "reference_urls": []}
        result = analyze_order.restore_source_quotes(data, source)
        self.assertEqual(result["fit_assessment"]["evidence"], source)
        analyze_order.validate(analyze_order.enforce_review_policy(result), source,
                               personalized=True, allowed_references=[])

    def test_invalid_types_and_unknown_actions_are_not_repaired(self):
        cases = [{"escalate": "false"}, {"next_action": "send_payment"},
                 {"fields": {"missing_data": "not an array"}}]
        for change in cases:
            with self.subTest(change=change):
                data = self.reply()
                data.update(change)
                with self.assertRaises((ValueError, TypeError, KeyError)):
                    analyze_order.validate(analyze_order.enforce_review_policy(data), "Нужен лендинг")

    def test_forcing_review_preserves_confidence_and_original_reply(self):
        reply = self.reply()
        reply["confidence"] = "medium"
        before = copy.deepcopy(reply)
        result = analyze_order.enforce_review_policy(reply)
        self.assertEqual(reply, before)
        self.assertEqual(result["confidence"], "medium")
        self.assertEqual(result["summary"], before["summary"])
        self.assertEqual(result["review_policy"]["reason"], "missing_data")
        analyze_order.validate(result, "Нужен лендинг")

    def test_validation_failure_is_distinguished_from_unavailable_api_without_leaking_keys(self):
        config = {"provider": "openai", "model": "mock", "role": "primary",
                  "api_key": "temporary-demo-credential", "base_url": "https://unused.invalid/v1"}
        error = ValueError("Ошибка JSON: temporary-demo-credential; Bearer hidden-token; sk-demo-secret")
        with patch("auth.provider_profiles", return_value=[config]), \
                patch("analyze_order._analyze_with", side_effect=error):
            result = analyze_order.analyze_text("Нужен лендинг", category="Сайты")
        detail = result["analysis_error"]
        self.assertIn("ValueError", detail)
        self.assertIn("Ошибка JSON", detail)
        self.assertNotIn("провайдера недоступны", detail)
        for value in (config["api_key"], "hidden-token", "sk-demo-secret"):
            self.assertNotIn(value, detail)
        self.assertIn("Ответ модели не прошёл проверку структуры", orders_web.format_analysis_error(detail))


if __name__ == "__main__":
    unittest.main()
