import unittest
from unittest.mock import patch

from kt4.compare import ARMS, CAPS, ComparisonClient, LIMITS, schedule
from junkie.openrouter import OpenRouterClient


class ComparisonTests(unittest.TestCase):
    def test_schedule(self):
        order = list(schedule(3))
        self.assertEqual(len(order), 12)
        for i in range(3):
            block = order[4*i:4*i+4]
            self.assertEqual({a for a, _ in block}, set(ARMS))
            self.assertEqual({r for _, r in block}, {i+1})
        self.assertEqual(len({a for a, _ in order[::4]}), 3)
        self.assertLessEqual(sum(CAPS.values()), 2.50)

    def test_limit_applies_to_worker(self):
        client = ComparisonClient("test", .1, 100, api_key="").for_request()
        with patch.object(OpenRouterClient, "complete_json") as complete:
            for purpose, limit in LIMITS.items():
                client.complete_json([], 10, purpose)
                complete.assert_called_with([], limit, purpose)
