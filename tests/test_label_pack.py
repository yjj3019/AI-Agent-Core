import importlib.util, os, unittest

_p = os.path.join(os.path.dirname(__file__), "..", "evals", "ops_label_pack.py")
_s = importlib.util.spec_from_file_location("ops_label_pack", _p)
M = importlib.util.module_from_spec(_s)
_s.loader.exec_module(M)


class LabelPack(unittest.TestCase):
    def test_sign_test_matches_the_hand_computed_values(self):
        self.assertAlmostEqual(M.sign_test(7, 3), 0.344, places=3)
        self.assertAlmostEqual(M.sign_test(21, 9), 0.043, places=3)
        self.assertEqual(M.sign_test(0, 0), 1.0)
        self.assertAlmostEqual(M.sign_test(5, 0), 0.0625, places=4)

    def test_kappa_is_one_for_identical_and_zero_for_chance_level(self):
        a = ["x", "y", "x", "y"]
        self.assertEqual(M.kappa(a, a), 1.0)
        self.assertAlmostEqual(M.kappa(["x", "x", "y", "y"], ["x", "y", "x", "y"]), 0.0)
        self.assertEqual(M.kappa(["x", "x"], ["x", "x"]), 1.0)


if __name__ == "__main__":
    unittest.main()
