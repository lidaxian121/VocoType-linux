import unittest

from fcitx5.backend.rime_handler import RimeHandler


class ShiftReleaseTests(unittest.TestCase):
    def setUp(self):
        self.handler = RimeHandler()
        self.handler.available = False

    def test_plain_shift_tap_stays_handled_and_toggles_ascii_mode(self):
        press = self.handler.process_key(self.handler.SHIFT_L_KEYVAL, 0)
        self.assertTrue(press["handled"])

        release = self.handler.process_key(
            self.handler.SHIFT_L_KEYVAL,
            self.handler.RELEASE_MASK,
        )

        self.assertTrue(release["handled"])
        self.assertTrue(release["ascii_mode"])

    def test_shift_release_passes_through_after_combo_use(self):
        self.handler.process_key(self.handler.SHIFT_L_KEYVAL, 0)

        combo = self.handler.process_key(ord("n"), self.handler.SHIFT_MASK | (1 << 2))
        self.assertFalse(combo["handled"])

        release = self.handler.process_key(
            self.handler.SHIFT_L_KEYVAL,
            self.handler.SHIFT_MASK | self.handler.RELEASE_MASK,
        )

        self.assertFalse(release["handled"])
        self.assertFalse(self.handler._shift_l_pressed)
        self.assertFalse(self.handler._shift_l_used)


if __name__ == "__main__":
    unittest.main()
