import unittest

from fcitx5.backend.rime_handler import RimeHandler


class ShiftReleaseTests(unittest.TestCase):
    """Shift_L press/release 必须全部透传给应用 (handled=False)，
    否则 Chrome 等依赖 press/release 跟踪的客户端会丢失 Shift 状态。
    """

    def setUp(self):
        self.handler = RimeHandler()
        # 禁用 Rime 以隔离 Shift 逻辑
        self.handler.available = False

    # ---- 点按切换 ascii_mode ----

    def test_tap_toggles_ascii_mode(self):
        """单独点按 Shift_L 应切换 ascii_mode。"""
        self.assertFalse(self.handler._ascii_mode)

        self.handler.process_key(self.handler.SHIFT_L_KEYVAL, 0)
        release = self.handler.process_key(
            self.handler.SHIFT_L_KEYVAL,
            self.handler.RELEASE_MASK,
        )

        self.assertTrue(release["ascii_mode"])

    def test_tap_press_not_swallowed(self):
        """Shift_L press 不应被吞掉。"""
        press = self.handler.process_key(self.handler.SHIFT_L_KEYVAL, 0)
        self.assertFalse(press["handled"])

    def test_tap_release_not_swallowed(self):
        """Shift_L release（点按）也不应被吞掉。"""
        self.handler.process_key(self.handler.SHIFT_L_KEYVAL, 0)
        release = self.handler.process_key(
            self.handler.SHIFT_L_KEYVAL,
            self.handler.RELEASE_MASK,
        )
        self.assertFalse(release["handled"])

    # ---- 组合键 (Shift + 其他键) ----

    def test_combo_does_not_toggle(self):
        """Shift_L 参与组合键后不应切换 ascii_mode。"""
        self.handler.process_key(self.handler.SHIFT_L_KEYVAL, 0)
        self.handler.process_key(ord("n"), self.handler.SHIFT_MASK | (1 << 2))

        release = self.handler.process_key(
            self.handler.SHIFT_L_KEYVAL,
            self.handler.SHIFT_MASK | self.handler.RELEASE_MASK,
        )

        self.assertFalse(release["handled"])
        self.assertFalse(release["ascii_mode"])

    def test_shift_enter_passes_through(self):
        """Shift+Enter 应透传给应用。"""
        self.handler.process_key(self.handler.SHIFT_L_KEYVAL, 0)

        enter = self.handler.process_key(65293, self.handler.SHIFT_MASK)  # Enter
        self.assertFalse(enter["handled"])

        release = self.handler.process_key(
            self.handler.SHIFT_L_KEYVAL,
            self.handler.SHIFT_MASK | self.handler.RELEASE_MASK,
        )
        self.assertFalse(release["handled"])
        self.assertFalse(release["ascii_mode"])

    # ---- 内部状态清理 ----

    def test_state_reset_after_tap(self):
        """点按完成后内部标记应清零。"""
        self.handler.process_key(self.handler.SHIFT_L_KEYVAL, 0)
        self.handler.process_key(self.handler.SHIFT_L_KEYVAL, self.handler.RELEASE_MASK)
        self.assertFalse(self.handler._shift_l_pressed)
        self.assertFalse(self.handler._shift_l_used)

    def test_state_reset_after_combo(self):
        """组合键完成后内部标记应清零。"""
        self.handler.process_key(self.handler.SHIFT_L_KEYVAL, 0)
        self.handler.process_key(ord("a"), self.handler.SHIFT_MASK)
        self.handler.process_key(
            self.handler.SHIFT_L_KEYVAL,
            self.handler.SHIFT_MASK | self.handler.RELEASE_MASK,
        )
        self.assertFalse(self.handler._shift_l_pressed)
        self.assertFalse(self.handler._shift_l_used)


if __name__ == "__main__":
    unittest.main()
