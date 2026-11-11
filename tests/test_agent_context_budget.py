"""Bounded context handling for multi-tool turns."""
from __future__ import annotations

import unittest

from src.runtime.multiagent import _fit_group


class FitGroupTests(unittest.TestCase):
    def test_large_multi_tool_turn_is_compacted_without_losing_pairings(self):
        group = [{
            "role": "assistant",
            "content": "x" * 5000,
            "tool_calls": [
                {"id": f"call-{index}", "type": "function",
                 "function": {"name": "read_file", "arguments": '{"path": "big.py"}'}}
                for index in range(3)
            ],
        }] + [{
            "role": "tool", "tool_call_id": f"call-{index}",
            "content": '{"ok":true,"content":"' + "y" * 30000 + '"}',
        } for index in range(3)]

        fitted = _fit_group(group, 12000)

        from src.runtime.autonomous import _json
        self.assertLessEqual(len(_json(fitted)), 12000)
        self.assertEqual([call["id"] for call in fitted[0]["tool_calls"]],
                         ["call-0", "call-1", "call-2"])
        self.assertEqual([message["tool_call_id"] for message in fitted[1:]],
                         ["call-0", "call-1", "call-2"])
        self.assertTrue(all('"truncated":true' in message["content"] for message in fitted[1:]))

    def test_small_group_is_returned_unchanged(self):
        group = [{"role": "assistant", "content": "done"}]
        self.assertIs(_fit_group(group, 100), group)


if __name__ == "__main__":
    unittest.main()
