# SPDX-License-Identifier: GPL-3.0-or-later
import unittest
from unittest import mock

from palemu.session import x11


class ErrorTest(unittest.TestCase):
    def test_an_x_error_doesn_t_end_the_process(self):
        """libX11's own handler exits. Ours is set before the first call that could fail."""
        lib = mock.Mock()
        with mock.patch.object(x11.ctypes, "CDLL", return_value=lib):
            x11.Display()
        calls = [c[0] for c in lib.method_calls]
        self.assertLess(calls.index("XSetErrorHandler"), calls.index("XOpenDisplay"))
        (handler,), _ = lib.XSetErrorHandler.call_args
        self.assertEqual(handler(None, None), 0)
        self.assertIs(handler, x11._on_error)           # a module's own: never freed while libX11 has it


if __name__ == "__main__":
    unittest.main()
