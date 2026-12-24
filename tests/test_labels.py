"""Unit tests for cross-monitor label uniqueness, prefix-freeness, and arrival stability."""
import unittest

from daemon.labels import ALPHABET, make_monitor_labels, partition_prefixes


class TestMultiMonitorLabels(unittest.TestCase):
    def test_single_monitor_uses_full_alphabet(self):
        labels = make_monitor_labels(15, 0, 1)
        self.assertEqual(labels, list(ALPHABET[:15]))
        labels_25 = make_monitor_labels(25, 0, 1)
        self.assertEqual(len(labels_25), 25)
        self.assertEqual(len(set(labels_25)), 25)
        self.assertTrue(all(len(l) == 2 for l in labels_25))

    def test_two_monitors_disjoint_unique_and_prefix_free_with_mixed_counts(self):
        # Monitor 0 has 8 items (1-char labels), monitor 1 has 120 items (2-char labels),
        # monitor 2 has 250 items (3-char labels) -> still globally unique & prefix-free!
        m0 = make_monitor_labels(5, 0, 3)
        m1 = make_monitor_labels(100, 1, 3)
        m2 = make_monitor_labels(250, 2, 3)

        all_labels = m0 + m1 + m2
        self.assertEqual(len(all_labels), len(set(all_labels)))

        # Prefix-free check across every pair of distinct labels
        label_set = set(all_labels)
        for lbl in all_labels:
            for k in range(1, len(lbl)):
                self.assertNotIn(lbl[:k], label_set, f"{lbl[:k]} is a prefix of {lbl}")

    def test_stability_when_later_monitors_arrive(self):
        # Monitor 0 labels depend only on (its item count, monitor_index=0, monitor_count=2),
        # NOT on how many items monitor 1 eventually detects.
        m0_before = make_monitor_labels(42, 0, 2)
        _ = make_monitor_labels(5, 1, 2)
        m0_with_small_m1 = make_monitor_labels(42, 0, 2)
        _ = make_monitor_labels(500, 1, 2)
        m0_with_large_m1 = make_monitor_labels(42, 0, 2)
        self.assertEqual(m0_before, m0_with_small_m1)
        self.assertEqual(m0_before, m0_with_large_m1)

    def test_many_monitors_fallback_gt_alphabet(self):
        buckets = partition_prefixes(25)
        self.assertEqual(len(buckets), 25)
        all_labels = []
        for idx in range(25):
            all_labels.extend(make_monitor_labels(12, idx, 25))
        self.assertEqual(len(all_labels), 25 * 12)
        self.assertEqual(len(set(all_labels)), len(all_labels))
        label_set = set(all_labels)
        for lbl in all_labels:
            for k in range(1, len(lbl)):
                self.assertNotIn(lbl[:k], label_set)


if __name__ == "__main__":
    unittest.main()
