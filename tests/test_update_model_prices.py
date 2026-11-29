import csv
import tempfile
import unittest
from pathlib import Path

from update_model_prices import (
    BILLING_START, OPEN, Price, apply_overrides, check_overlaps, copilot_history, model_key,
    models_dev_rows, parse_price, parse_threshold, write_csv,
)


JULY = "2026-07-09T18:28:52Z"
JULY_US = 1783621732000000
AUGUST = "2026-08-20T23:21:14Z"
AUGUST_US = 1787268074000000


def entry(model, input, output, cached="$0.10", write="Not applicable", threshold="Not applicable"):
    return {"model": model, "threshold": threshold, "input": input, "cached_input": cached,
            "cache_write": write, "output": output}


def price(model, pricing="github-copilot", **kwargs):
    values = dict(valid_from=0, valid_to=OPEN, min_input_tokens=0, max_input_tokens=OPEN,
                  input=1.0, cache_read=0.1, cache_write=1.25, output=5.0, estimate=False, source="test")
    values.update(kwargs)
    return Price(pricing, model, **values)


class ModelKeyTest(unittest.TestCase):
    def test_github_display_names(self):
        self.assertEqual(model_key("Claude Opus 5.5"), "claude-opus-5.5")
        self.assertEqual(model_key("GPT-5.6 Sol[^gpt-56-sol-promo]"), "gpt-5.6-sol")
        self.assertEqual(model_key("GPT-5.3-Codex"), "gpt-5.3-codex")
        self.assertEqual(model_key("Claude Opus 4.8 (fast mode) (preview)"), "claude-opus-4.8-fast")

    def test_provider_ids(self):
        self.assertEqual(model_key("claude-opus-5-5"), "claude-opus-5.5")
        self.assertEqual(model_key("claude-haiku-4-5-20251001"), "claude-haiku-4.5")
        self.assertEqual(model_key("gpt-4o-mini-2024-07-18"), "gpt-4o-mini")
        self.assertEqual(model_key("anthropic/claude-opus-5.5"), "claude-opus-5.5")
        self.assertEqual(model_key("gemini-3.1-pro-preview"), "gemini-3.1-pro")
        self.assertEqual(model_key("gemma-4-26b-a4b-it"), "gemma-4-26b-a4b-it")


class ParseTest(unittest.TestCase):
    def test_prices(self):
        self.assertEqual(parse_price("$4.00"), 4.0)
        self.assertEqual(parse_price("$0.175"), 0.175)
        self.assertIsNone(parse_price("Not applicable"))
        self.assertIsNone(parse_price(None))
        with self.assertRaises(ValueError):
            parse_price("free")

    def test_thresholds_are_half_open_bands(self):
        self.assertEqual(parse_threshold("≤ 272K"), (0, 272_001))
        self.assertEqual(parse_threshold("> 272K"), (272_001, OPEN))
        self.assertEqual(parse_threshold("Not applicable"), (0, OPEN))


class CopilotHistoryTest(unittest.TestCase):
    def test_price_change_starts_at_commit_time_and_early_rows_are_estimates(self):
        rows = copilot_history([
            {"sha": "aaaaaaaaaa", "date": JULY, "entries": [entry("GPT-5.6 Sol", "$5.00", "$30.00")]},
            {"sha": "bbbbbbbbbb", "date": AUGUST, "entries": [entry("GPT-5.6 Sol[^promo]", "$2.50", "$15.00")]},
        ], [])

        self.assertEqual([(r.valid_from, r.valid_to, r.input, r.estimate) for r in rows], [
            (0, BILLING_START, 5.0, True),
            (BILLING_START, AUGUST_US, 5.0, False),
            (AUGUST_US, OPEN, 2.5, False),
        ])
        self.assertEqual(rows[-1].source, "github/docs@bbbbbbbbb")

    def test_unchanged_and_removed_models_keep_their_price(self):
        rows = copilot_history([
            {"sha": "a", "date": JULY, "entries": [entry("Old", "$1.00", "$5.00"), entry("Same", "$1.00", "$5.00")]},
            {"sha": "b", "date": AUGUST, "entries": [entry("Same", "$1.00", "$5.00")]},
        ], [])

        old = [r for r in rows if r.model == "old" and not r.estimate]
        same = [r for r in rows if r.model == "same" and not r.estimate]
        self.assertEqual([(r.valid_from, r.valid_to) for r in old], [(BILLING_START, OPEN)])
        self.assertEqual([(r.valid_from, r.valid_to) for r in same], [(BILLING_START, OPEN)])

    def test_tiers_become_bands(self):
        rows = copilot_history([{"sha": "a", "date": JULY, "entries": [
            entry("GPT-5.6 Sol", "$4.00", "$20.00", threshold="≤ 272K"),
            entry("GPT-5.6 Sol", "$8.00", "$30.00", threshold="> 272K"),
        ]}], [])

        current = [r for r in rows if not r.estimate]
        self.assertEqual([(r.min_input_tokens, r.max_input_tokens, r.input) for r in current],
                         [(0, 272_001, 4.0), (272_001, OPEN, 8.0)])

    def test_backdate_fills_a_missing_price_from_a_later_fix(self):
        rows = copilot_history([
            {"sha": "a", "date": JULY, "entries": [entry("GPT-5.6 Sol", "$5.00", "$30.00")]},
            {"sha": "fix1234", "date": AUGUST, "entries": [entry("GPT-5.6 Sol", "$5.00", "$30.00", write="$6.25")]},
        ], [{"commit": "fix", "field": "cache_write", "models": ["gpt-5.6-sol"]}])

        self.assertEqual({r.cache_write for r in rows}, {6.25})


class ModelsDevTest(unittest.TestCase):
    def test_tiers_inherit_missing_prices_and_shortest_id_wins(self):
        api = {
            "anthropic": {"models": {
                "claude-haiku-4-5": {"cost": {"input": 1, "output": 5, "cache_read": 0.1, "cache_write": 1.25}},
                "claude-haiku-4-5-20251001": {"cost": {"input": 1, "output": 5, "cache_read": 0.1, "cache_write": 1.25}},
            }},
            "openai": {"models": {}},
            "google": {"models": {"gemini-3.1-pro-preview": {"cost": {
                "input": 2, "output": 12, "cache_read": 0.2,
                "tiers": [{"input": 4, "output": 18, "cache_read": 0.4, "tier": {"type": "context", "size": 200000}}],
            }}}},
            "openrouter": {"models": {
                "anthropic/claude-haiku-4.5": {"cost": {"input": 1, "output": 5, "reasoning": 10}},
                "meta/llama": {"cost": {"input": 1, "output": 1}},
            }},
        }

        rows, warnings = models_dev_rows(api)

        self.assertEqual([(r.pricing, r.model) for r in rows if r.pricing == "anthropic"],
                         [("anthropic", "claude-haiku-4.5")])
        gemini = [r for r in rows if r.pricing == "google"]
        self.assertEqual([(r.min_input_tokens, r.max_input_tokens, r.input, r.cache_write) for r in gemini],
                         [(0, 200_001, 2.0, 0.0), (200_001, OPEN, 4.0, 0.0)])
        self.assertEqual([r.model for r in rows if r.pricing == "openrouter"], ["claude-haiku-4.5"])
        self.assertEqual(len(warnings), 1)
        self.assertIn("reasoning", warnings[0])


class OverridesTest(unittest.TestCase):
    def test_prices_replace_rows_and_aliases_copy_them(self):
        rows = [price("gpt-4o-mini"), price("gpt-4o-mini", pricing="openai")]

        result = apply_overrides(rows, {
            "prices": [{"pricing": "github-copilot", "note": "free", "models": ["gpt-4o-mini"],
                        "input": 0, "cache_read": 0, "cache_write": 0, "output": 0}],
            "aliases": {"gpt-4o-mini-2024-07-18": "gpt-4o-mini"},
        })

        self.assertEqual(sorted((r.pricing, r.model, r.input) for r in result), [
            ("github-copilot", "gpt-4o-mini", 0.0),
            ("github-copilot", "gpt-4o-mini-2024-07-18", 0.0),
            ("openai", "gpt-4o-mini", 1.0),
            ("openai", "gpt-4o-mini-2024-07-18", 1.0),
        ])

    def test_alias_to_unknown_model_fails(self):
        with self.assertRaises(ValueError):
            apply_overrides([], {"aliases": {"x-2025": "x"}})


class OutputTest(unittest.TestCase):
    def test_overlapping_rows_fail(self):
        check_overlaps([price("a", valid_to=10), price("a", valid_from=10)])
        check_overlaps([price("a", max_input_tokens=10), price("a", min_input_tokens=10)])
        with self.assertRaises(ValueError):
            check_overlaps([price("a", valid_to=11), price("a", valid_from=10)])

    def test_csv(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "prices.csv"
            write_csv([price("a", input=0.175, estimate=True)], path)
            rows = list(csv.DictReader(path.open()))

        self.assertEqual(rows[0]["input"], "0.175")
        self.assertEqual(rows[0]["cache_write"], "1.25")
        self.assertEqual(rows[0]["estimate"], "true")
        self.assertEqual(rows[0]["valid_to"], str(OPEN))


if __name__ == "__main__":
    unittest.main()
