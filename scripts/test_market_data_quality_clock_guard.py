import unittest
from market_data_quality_clock_guard import inspect_observations


def observation(oid="one", timestamp=1000, price=10.0, provider="test-provider"):
    return {"observation_id": oid, "provider": provider,
            "instrument": "TEST", "observed_at_ms": timestamp, "price": price}


class DataClockTests(unittest.TestCase):
    def test_oversized_integer_price_rejected(self):
        self.assertEqual(inspect_observations([observation(price=10**400)],
                                             now_ms=1000)["status"], "rejected")

    def test_good_research_observation(self):
        result = inspect_observations([observation()], now_ms=1000)
        self.assertTrue(result["all_accepted"])
        self.assertFalse(result["live_trading_authorized"])
    def test_stale(self):
        result = inspect_observations([observation()], now_ms=7000)
        self.assertIn("stale_observation", result["findings"][0]["flags"])
    def test_future_skew(self):
        result = inspect_observations([observation(timestamp=3000)], now_ms=1000)
        self.assertIn("future_clock_skew", result["findings"][0]["flags"])
    def test_duplicate(self):
        result = inspect_observations([observation(), observation()], now_ms=1000)
        self.assertIn("duplicate_observation_id", result["findings"][1]["flags"])
    def test_nan_rejected(self):
        self.assertEqual(inspect_observations([observation(price=float("nan"))],
                                             now_ms=1000)["status"], "rejected")
    def test_boolean_timestamp_rejected(self):
        self.assertEqual(inspect_observations([observation(timestamp=True)],
                                             now_ms=1000)["status"], "rejected")
    def test_conflicting_duplicate_id_and_padded_id(self):
        result = inspect_observations(
            [observation(), observation(oid=" one ", price=11.0)], now_ms=1000)
        flags = result["findings"][1]["flags"]
        self.assertIn("duplicate_observation_id", flags)
        self.assertIn("conflicting_observation_id", flags)
        self.assertFalse(result["all_accepted"])
    def test_cross_provider_conflict_and_same_provider_duplicate(self):
        conflict = inspect_observations(
            [observation(), observation(oid="two", price=11.0,
                                        provider="other")], now_ms=1000)
        self.assertIn("conflicting_observation",
                      conflict["findings"][1]["flags"])
        duplicate = inspect_observations(
            [observation(), observation(oid="two")], now_ms=1000)
        self.assertIn("duplicate_observation",
                      duplicate["findings"][1]["flags"])
        corroborated = inspect_observations(
            [observation(), observation(oid="two", provider="other")],
            now_ms=1000)
        self.assertTrue(corroborated["all_accepted"])
    def test_price_outlier_cannot_mask_itself(self):
        batch = [observation(oid=str(i), timestamp=1000 + i)
                 for i in range(9)]
        batch.append(observation(oid="bad", timestamp=1009, price=10000.0))
        result = inspect_observations(batch, now_ms=1009)
        self.assertIn("price_outlier", result["findings"][9]["flags"])
        self.assertFalse(result["all_accepted"])
    def test_untrusted_clock_configuration_rejected(self):
        self.assertEqual(inspect_observations([observation()], now_ms=True)["status"], "rejected")


if __name__ == "__main__":
    unittest.main()
