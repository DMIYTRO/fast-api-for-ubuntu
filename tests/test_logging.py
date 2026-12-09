import logging
import tempfile
import unittest
from pathlib import Path

from server.logging_config import configure_logging, shutdown_logging
from server.settings import Settings


class PersistentLoggingTests(unittest.TestCase):
    def test_rotates_journal_and_keeps_native_fault_file(self):
        with tempfile.TemporaryDirectory() as directory:
            try:
                log_dir = Path(directory) / "logs"
                settings = Settings(
                    database_url="sqlite://",
                    password_hash=None,
                    log_dir=log_dir,
                    log_max_bytes=1024,
                    log_backup_count=2,
                )
                log_path = configure_logging(settings)
                logger = logging.getLogger("image_magic.test")
                for index in range(100):
                    logger.info(
                        "rotation-check index=%d payload=%s", index, "x" * 80
                    )

                self.assertTrue(log_path.is_file())
                self.assertTrue((log_dir / "image-magic.log.1").is_file())
                self.assertTrue((log_dir / "image-magic-fault.log").is_file())
            finally:
                shutdown_logging()


if __name__ == "__main__":
    unittest.main()


class ExternalLoggersReachJournalTests(unittest.TestCase):
    def test_pitstop_and_callas_loggers_write_to_app_file_without_duplicates(self):
        with tempfile.TemporaryDirectory() as directory:
            try:
                settings = Settings(
                    database_url="sqlite://", password_hash=None,
                    log_dir=Path(directory) / "logs", log_max_bytes=1_000_000,
                    log_backup_count=1,
                )
                log_path = configure_logging(settings)
                configure_logging(settings)  # повторная настройка не дублирует строки
                logging.getLogger("services.pitstop.concurrency").warning("serial-mode-marker")
                logging.getLogger("services.pitstop.service").info("retry-info-marker")
                logging.getLogger("services.callas.client").warning("callas-warn-marker")
                logging.getLogger("services.callas.client").info("callas-job-info-marker")
                logging.getLogger("services.callas_fix").warning("fix-warn-marker")
                for handler in logging.getLogger("services.pitstop").handlers:
                    handler.flush()
                text = log_path.read_text(encoding="utf-8")
                self.assertEqual(text.count("serial-mode-marker"), 1)
                self.assertEqual(text.count("retry-info-marker"), 1)
                self.assertEqual(text.count("callas-warn-marker"), 1)
                self.assertEqual(text.count("fix-warn-marker"), 1)
                self.assertNotIn("callas-job-info-marker", text)
                self.assertIn("| services.pitstop.concurrency |", text)
            finally:
                shutdown_logging()
        self.assertEqual(logging.getLogger("services.pitstop").handlers, [])



    def test_foreign_handlers_on_external_loggers_are_kept(self):
        foreign = logging.NullHandler()
        external = logging.getLogger("services.callas")
        external.addHandler(foreign)
        with tempfile.TemporaryDirectory() as directory:
            try:
                settings = Settings(
                    database_url="sqlite://", password_hash=None,
                    log_dir=Path(directory) / "logs", log_max_bytes=1_000_000,
                    log_backup_count=1,
                )
                configure_logging(settings)
                configure_logging(settings)
                self.assertIn(foreign, external.handlers)
                self.assertEqual(len(external.handlers), 2)
            finally:
                shutdown_logging()
                self.assertEqual(external.handlers, [foreign])
                external.removeHandler(foreign)
