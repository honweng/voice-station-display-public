import importlib.util
from pathlib import Path
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("native_duplex", ROOT / "native-duplex.py")
native = importlib.util.module_from_spec(spec)
spec.loader.exec_module(native)


class RecoveryTests(unittest.TestCase):
    def test_lost_session_reconnects_once(self):
        with mock.patch.object(native, "main", side_effect=[native.GatewaySessionLost("closed"), None]) as main, \
                mock.patch.object(native.time, "sleep") as sleep:
            native.run_with_recovery()
        self.assertEqual(main.call_args_list, [mock.call(), mock.call(reconnecting=True)])
        sleep.assert_called_once_with(1.5)

    def test_second_failure_is_not_retried(self):
        with mock.patch.object(native, "main", side_effect=native.GatewaySessionLost("closed")) as main, \
                mock.patch.object(native.time, "sleep"):
            with self.assertRaises(native.GatewaySessionLost):
                native.run_with_recovery()
        self.assertEqual(main.call_count, 2)

    def test_unrelated_errors_are_not_retried(self):
        with mock.patch.object(native, "main", side_effect=ValueError("invalid")) as main:
            with self.assertRaises(ValueError):
                native.run_with_recovery()
        main.assert_called_once()
