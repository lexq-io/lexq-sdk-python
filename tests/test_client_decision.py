"""What a decision carries, and how its numbers go out and come back."""

import json
import pickle
import unittest
from decimal import Decimal
from typing import Any

from fake_lexq import FakeLexq, client_for, decision, echo, json_answer, raw

import lexq

# The single-group response that the Execution API reference shows
# (https://docs.lexq.io/api/execution.md, "Response"), as the reference writes it.
DOCUMENTED = b"""{
  "result": "SUCCESS",
  "data": {
    "traceId": "2e31f2b8-...",
    "executedAt": "2026-04-27T09:44:10.512384Z",
    "totalProcessingTimeMs": 3,
    "inputFacts": {
      "userId": "user_abc",
      "paymentAmount": 150000,
      "customerTier": "VIP"
    },
    "inputContexts": {
      "channel": "mobile-app"
    },
    "mutatedFacts": {
      "paymentAmount": 135000
    },
    "generatedVariables": {
      "paymentAmount__delta": -15000
    },
    "executionTraces": [
      {
        "policyGroupId": "01f2b274-...",
        "policyVersionId": "a6062090-...",
        "ruleId": "3b16ced1-...",
        "ruleName": "VIP 10% Discount",
        "matched": true,
        "matchExpression": "(customerTier == 'VIP') && (paymentAmount >= 100000)",
        "generatedActions": [
          {
            "type": "MUTATE_FACT",
            "parameters": { "method": "PERCENTAGE", "operand": 10, "operator": "SUB", "targetVar": "paymentAmount" }
          }
        ]
      }
    ],
    "decisionTraces": [
      {
        "ruleId": "3b16ced1-...",
        "ruleName": "VIP 10% Discount",
        "policyGroupId": "01f2b274-...",
        "policyVersionId": "a6062090-...",
        "status": "SELECTED",
        "reasonCode": "FINAL_WINNER",
        "reasonDetail": null
      }
    ]
  }
}"""


def decided(responder: Any, facts: Any = None, contexts: Any = None) -> lexq.DecisionResult:
    with FakeLexq(responder) as fake:
        result = client_for(fake).execute("g", facts or {}, contexts=contexts, fallback=lambda e: e)
    assert isinstance(result, lexq.DecisionResult), result
    return result


def refused(data: Any) -> str:
    with FakeLexq(json_answer(200, {"result": "SUCCESS", "data": data})) as fake:
        result = client_for(fake).execute("g", {}, fallback=lambda e: e)
    assert isinstance(result, lexq.FallbackResult), result
    return str(result.error)


class DecisionTest(unittest.TestCase):
    def test_the_decision_carries_the_response_the_execution_api_reference_shows(self) -> None:
        result = decided(raw(200, DOCUMENTED))
        documented = json.loads(DOCUMENTED)["data"]
        self.assertEqual(list(result.data), list(documented))
        self.assertEqual(result.source, "lexq")
        self.assertEqual(result.trace_id, "2e31f2b8-...")
        self.assertEqual(result.executed_at, "2026-04-27T09:44:10.512384Z")
        self.assertEqual(result.total_processing_time_ms, 3)
        self.assertIs(type(result.total_processing_time_ms), int)
        self.assertEqual(result.input_facts, {"userId": "user_abc", "paymentAmount": Decimal(150000), "customerTier": "VIP"})
        self.assertEqual(result.input_contexts, {"channel": "mobile-app"})
        self.assertEqual(result.mutated_facts, {"paymentAmount": Decimal(135000)})
        self.assertEqual(result.generated_variables, {"paymentAmount__delta": Decimal(-15000)})
        self.assertEqual(result.execution_traces[0]["generatedActions"][0]["parameters"]["operand"], Decimal(10))
        self.assertEqual(result.decision_traces[0]["status"], "SELECTED")
        self.assertIsNone(result.decision_traces[0]["reasonDetail"])

    def test_a_field_lexq_adds_later_reaches_the_caller_with_its_numbers_exact(self) -> None:
        result = decided(decision({"riskScore": 1.5, "later": {"rate": 0.10, "list": [1.50]}}))
        body = raw(200, b'{"result":"SUCCESS","data":{"traceId":"t","executedAt":"x","totalProcessingTimeMs":1,'
                        b'"later":{"rate":0.10,"amounts":[1.50,1E+400]}}}')
        later = decided(body).data["later"]
        self.assertEqual(str(later["rate"]), "0.10")
        self.assertEqual([str(n) for n in later["amounts"]], ["1.50", "1E+400"])
        self.assertEqual(result.data["riskScore"], Decimal("1.5"))

    def test_source_is_the_clients_even_when_lexqs_data_has_a_field_named_source(self) -> None:
        result = decided(decision({"source": "fallback"}))
        self.assertEqual(result.source, "lexq")
        self.assertEqual(result.data["source"], "fallback")

    def test_keys_that_name_attributes_stay_ordinary_keys(self) -> None:
        keys = {"__class__": 1, "__proto__": 2, "@class": 3, "@type": 4, "__dict__": 5, "data": 6, "trace_id": 7}
        result = decided(decision({"inputFacts": keys}))
        self.assertEqual(dict(result.input_facts), {k: Decimal(v) for k, v in keys.items()})
        self.assertIs(type(result), lexq.DecisionResult)
        self.assertEqual(result.trace_id, "trace-1")

    def test_the_fact_layers_come_back_as_lexq_sent_them_each_on_its_own(self) -> None:
        result = decided(decision({
            "inputFacts": {"amount": 100, "isBlocked": False},
            "mutatedFacts": {"amount": 90},
            "generatedVariables": {"amount__delta": -10, "discountApplied": True},
        }))
        self.assertEqual(result.input_facts, {"amount": Decimal(100), "isBlocked": False})
        self.assertEqual(result.mutated_facts, {"amount": Decimal(90)})
        self.assertEqual(result.generated_variables, {"amount__delta": Decimal(-10), "discountApplied": True})

    def test_a_layer_the_contexts_or_a_trace_list_that_lexq_leaves_out_or_sends_as_null_is_empty(self) -> None:
        names = ["inputFacts", "inputContexts", "mutatedFacts", "generatedVariables", "executionTraces", "decisionTraces"]
        base = {"traceId": "t", "executedAt": "x", "totalProcessingTimeMs": 1}
        for data in (base, {**base, **dict.fromkeys(names)}):
            with self.subTest(null=len(data) > len(base)):
                result = decided(json_answer(200, {"result": "SUCCESS", "data": data}))
                self.assertEqual(
                    [dict(result.input_facts), dict(result.input_contexts), dict(result.mutated_facts),
                     dict(result.generated_variables), list(result.execution_traces), list(result.decision_traces)],
                    [{}, {}, {}, {}, [], []],
                )

    def test_a_decision_that_is_missing_a_field_or_has_one_of_the_wrong_type_is_a_failure_that_names_what_is_wrong(self) -> None:
        good: dict[str, Any] = {"traceId": "t", "executedAt": "x", "totalProcessingTimeMs": 1}
        prefix = "LexQ answered 200 with result SUCCESS but a decision "
        cases = [
            ({**good, "traceId": None}, "without a traceId"),
            ({**good, "traceId": ""}, "without a traceId"),
            ({**good, "traceId": 7}, "without a traceId"),
            ({k: v for k, v in good.items() if k != "executedAt"}, "without executedAt"),
            ({**good, "executedAt": ""}, "without executedAt"),
            ({**good, "totalProcessingTimeMs": "3"}, "whose totalProcessingTimeMs is not a number"),
            ({**good, "totalProcessingTimeMs": None}, "whose totalProcessingTimeMs is not a number"),
            ({**good, "totalProcessingTimeMs": 3.5}, "whose totalProcessingTimeMs is not a whole number that fits in 64 bits"),
            ({**good, "totalProcessingTimeMs": 2**63}, "whose totalProcessingTimeMs is not a whole number that fits in 64 bits"),
            ({**good, "inputFacts": []}, "whose inputFacts is not an object"),
            ({**good, "inputContexts": "x"}, "whose inputContexts is not an object"),
            ({**good, "mutatedFacts": 1}, "whose mutatedFacts is not an object"),
            ({**good, "generatedVariables": [{}]}, "whose generatedVariables is not an object"),
            ({**good, "executionTraces": {}}, "whose executionTraces is not a list of objects"),
            ({**good, "decisionTraces": [{}, 1]}, "whose decisionTraces is not a list of objects"),
        ]
        for data, problem in cases:
            with self.subTest(problem=problem, data=data):
                self.assertEqual(refused(data), prefix + problem)
        # A whole number written with a fraction, and the edges of a signed 64-bit integer.
        for written, value in ((b"3.0", 3), (b"-9223372036854775808", -(2**63)), (b"9223372036854775807", 2**63 - 1)):
            result = decided(raw(200, b'{"result":"SUCCESS","data":{"traceId":"t","executedAt":"x","totalProcessingTimeMs":'
                                 + written + b"}}"))
            self.assertEqual(result.total_processing_time_ms, value)
            self.assertIs(type(result.data["totalProcessingTimeMs"]), int)

    def test_a_total_processing_time_with_a_huge_exponent_is_refused_without_writing_its_digits(self) -> None:
        body = b'{"result":"SUCCESS","data":{"traceId":"t","executedAt":"x","totalProcessingTimeMs":1E+999999999}}'
        with FakeLexq(raw(200, body)) as fake:
            result = client_for(fake).execute("g", {}, fallback=lambda e: e)
        assert isinstance(result, lexq.FallbackResult)
        self.assertTrue(str(result.error).endswith("whose totalProcessingTimeMs is not a whole number that fits in 64 bits"))

    def test_a_value_that_holds_a_lexq_enum_arrives_as_lexq_sent_it(self) -> None:
        result = decided(decision({"decisionTraces": [{"status": None}, {"status": "ADDED_LATER"}]}))
        self.assertEqual([t["status"] for t in result.decision_traces], [None, "ADDED_LATER"])

    def test_a_decision_survives_pickling(self) -> None:
        result = decided(raw(200, DOCUMENTED))
        # Unpickles only the bytes this test just made from its own result.
        copy = pickle.loads(pickle.dumps(result))
        self.assertEqual((type(copy), copy.trace_id, dict(copy.data)), (lexq.DecisionResult, result.trace_id, dict(result.data)))
        with self.assertRaises(TypeError):
            copy.data["traceId"] = "other"  # type: ignore[index]

    def test_the_top_of_the_data_is_read_only(self) -> None:
        result = decided(decision())
        with self.assertRaises(TypeError):
            result.data["traceId"] = "other"  # type: ignore[index]
        with self.assertRaises(AttributeError):
            result.source = "fallback"  # type: ignore[misc]

    def test_the_text_of_a_result_holds_no_fact_and_stays_on_one_line(self) -> None:
        result = decided(decision({"traceId": "t\nINFO forged", "inputFacts": {"card": "4111-secret"}}))
        self.assertEqual(repr(result), "DecisionResult(trace_id='t\\nINFO forged')")
        with FakeLexq(json_answer(400, {"result": "ERROR"})) as fake:
            fallback = client_for(fake).execute("g", {"card": "4111-secret"}, fallback=lambda e: {"card": "4111-secret"})
        self.assertEqual(repr(fallback), "FallbackResult(reason='response')")

    def test_an_amount_with_more_than_34_significant_digits_goes_out_and_comes_back_with_every_digit(self) -> None:
        amount = Decimal("1234567890123456789012345678901234567.0123456789")
        result = decided(echo(), {"amount": amount})
        self.assertEqual(str(result.input_facts["amount"]), str(amount))

    def test_every_number_comes_back_with_the_digits_and_the_scale_lexq_wrote_and_goes_back_out_the_same(self) -> None:
        written = b'{"a":1.50,"b":1E+400,"c":1E-7,"d":-0.0,"e":0.0000001,"f":150000}'
        result = decided(raw(200, b'{"result":"SUCCESS","data":{"traceId":"t","executedAt":"x","totalProcessingTimeMs":1,'
                             b'"inputFacts":' + written + b"}}"))
        self.assertEqual({k: str(v) for k, v in result.input_facts.items()},
                         {"a": "1.50", "b": "1E+400", "c": "1E-7", "d": "-0.0", "e": "1E-7", "f": "150000"})
        with FakeLexq(echo()) as fake:
            client_for(fake).execute("g", dict(result.input_facts), fallback=lambda e: e)
        self.assertEqual(fake.received[0].body, b'{"facts":{"a":1.50,"b":1E+400,"c":1E-7,"d":-0.0,"e":1E-7,"f":150000}}')

    def test_a_string_is_sent_as_a_string_not_as_a_number(self) -> None:
        result = decided(echo(), {"amount": "150000"})
        self.assertEqual(result.input_facts["amount"], "150000")


if __name__ == "__main__":
    unittest.main()
