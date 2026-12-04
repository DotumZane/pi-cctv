import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from cctv import journal_keep
from cctv.runtime import DeviceRuntime


class JournalKeepTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.conf_dir = Path(self.tmp.name) / "journald.conf.d"

    def tearDown(self):
        self.tmp.cleanup()

    def test_journal_is_kept_on_the_card_with_a_small_cap(self):
        self.assertTrue(journal_keep.configure(self.conf_dir, True))
        path = self.conf_dir / journal_keep.CONF_NAME
        content = path.read_text()
        self.assertIn("[Journal]\nStorage=persistent\n", content)
        self.assertIn("SystemMaxUse=64M", content)
        self.assertIn("MaxRetentionSec=7day", content)
        self.assertEqual(path.stat().st_mode & 0o777, 0o644)

    def test_unchanged_setting_is_not_rewritten(self):
        self.assertTrue(journal_keep.configure(self.conf_dir, True))
        self.assertFalse(journal_keep.configure(self.conf_dir, True))

    def test_skips_systems_without_journald(self):
        self.assertFalse(journal_keep.configure(self.conf_dir, False))
        self.assertFalse((self.conf_dir / journal_keep.CONF_NAME).exists())

    def test_agent_restarts_journald_only_when_the_setting_changed(self):
        runtime = DeviceRuntime("camera", "cam-1", "Cam", "", "http://server", "media")
        with patch("cctv.journal_keep.configure", return_value=True), \
                patch("cctv.journal_keep.apply") as apply:
            runtime.configure_log_storage()
        apply.assert_called_once()
        with patch("cctv.journal_keep.configure", return_value=False), \
                patch("cctv.journal_keep.apply") as apply:
            runtime.configure_log_storage()
        apply.assert_not_called()
