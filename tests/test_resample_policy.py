import unittest

from processing.resample_policy import ResampleDecision, analyze_resample


class ResamplePolicyTests(unittest.TestCase):
    def test_metadata_noise_is_accepted(self):
        plan = analyze_resample((94.0, 54.1), (94.0, 54.0), (300.0, 300.0))
        self.assertEqual(plan.decision, ResampleDecision.ACCEPT)

    def test_small_difference_is_auto_corrected(self):
        plan = analyze_resample((94.0, 54.3), (94.0, 54.0), (300.0, 300.0))
        self.assertEqual(plan.decision, ResampleDecision.AUTO_CORRECT)
        self.assertAlmostEqual(plan.crop_mm[1], 0.3)

    def test_medium_crop_requires_confirmation_with_explicit_thresholds(self):
        plan = analyze_resample(
            (960.0, 560.0), (94.0, 54.0), (300.0, 300.0),
            auto_crop_mm=0.5, confirm_crop_mm=2.0, shrink_confirm_pct=None,
        )
        self.assertEqual(plan.decision, ResampleDecision.ASK_CONFIRMATION)

    def test_default_limit_auto_corrects_up_to_four_mm(self):
        # Large downscale: automatic only when it raises a low source resolution.
        plan = analyze_resample((960.0, 560.0), (94.0, 54.0), (30.0, 30.0))
        self.assertEqual(plan.decision, ResampleDecision.AUTO_CORRECT)
        self.assertLessEqual(max(plan.crop_mm), 4.0)

    def test_moderate_high_dpi_downscale_needs_confirmation(self):
        # 100x58 → 94x54: 6 мм — больше авто 2 мм, но уменьшение 6% меньше предела 10%.
        plan = analyze_resample((100.0, 58.0), (94.0, 54.0), (300.0, 300.0))
        self.assertEqual(plan.decision, ResampleDecision.ASK_CONFIRMATION)
        self.assertIn("предела авто 2.0 мм", plan.reason)

    def test_large_high_dpi_downscale_is_rejected(self):
        # В 10 раз больше формата при 300 DPI — другой формат, а не погрешность.
        plan = analyze_resample((960.0, 560.0), (94.0, 54.0), (300.0, 300.0))
        self.assertEqual(plan.decision, ResampleDecision.REJECT)
        self.assertIn("больше предела 10%", plan.reason)

    def test_bad_orientation_and_proportions_are_rejected(self):
        plan = analyze_resample((202.0, 214.0), (214.0, 152.0), (300.0, 300.0))
        self.assertEqual(plan.decision, ResampleDecision.REJECT)

    def test_only_mismatched_side_needs_rotation(self):
        face = analyze_resample((94.0, 54.0), (94.0, 54.0), (300.0, 300.0))
        back = analyze_resample((54.0, 94.0), (94.0, 54.0), (300.0, 300.0))
        self.assertEqual(face.rotation_degrees, 0)
        self.assertEqual(back.rotation_degrees, 90)
        self.assertEqual(back.decision, ResampleDecision.AUTO_CORRECT)

    def test_small_enlargement_below_minimum_dpi_is_rejected(self):
        plan = analyze_resample((93.5, 54.0), (94.0, 54.0), (250.0, 250.0))
        self.assertEqual(plan.decision, ResampleDecision.REJECT)


if __name__ == "__main__":
    unittest.main()
