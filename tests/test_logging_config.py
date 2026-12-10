"""Tests for tiny_osm._logging."""

from __future__ import annotations

import logging

import pytest

from tiny_osm._logging import (
    _validate_level,
    configure_logger,
    generate_log_path,
    get_log_file_path,
    logger,
)


@pytest.fixture(autouse=True)
def _reset_logger():
    """Restore logger state after each test."""
    import tiny_osm._logging as mod

    original_file_handler = mod._file_handler
    original_console_handler = mod._console_handler
    original_handlers = list(logger.handlers)
    original_console_level = mod._console_handler.level if mod._console_handler else logging.WARNING

    yield

    # Restore file handler
    if mod._file_handler is not None and mod._file_handler is not original_file_handler:
        logger.removeHandler(mod._file_handler)
        mod._file_handler.close()
    mod._file_handler = original_file_handler

    # Restore console handler
    mod._console_handler = original_console_handler
    if original_console_handler is not None:
        original_console_handler.setLevel(original_console_level)

    # Restore handler list
    logger.handlers = original_handlers


class TestLogger:
    def test_logger_name(self):
        assert logger.name == "tiny_osm"

    def test_logger_level_is_debug(self):
        assert logger.level == logging.DEBUG

    def test_logger_does_not_propagate(self):
        assert logger.propagate is False

    def test_default_console_handler_is_warning(self):
        import tiny_osm._logging as mod

        assert mod._console_handler is not None
        assert mod._console_handler.level == logging.WARNING


class TestValidateLevel:
    @pytest.mark.parametrize(
        ("level_str", "expected"),
        [
            ("DEBUG", logging.DEBUG),
            ("INFO", logging.INFO),
            ("WARNING", logging.WARNING),
            ("ERROR", logging.ERROR),
            ("CRITICAL", logging.CRITICAL),
        ],
    )
    def test_valid_string_levels(self, level_str, expected):
        assert _validate_level(level_str) == expected

    def test_case_insensitive(self):
        assert _validate_level("debug") == logging.DEBUG

    def test_invalid_string_raises(self):
        with pytest.raises(ValueError, match="Invalid log level"):
            _validate_level("TRACE")

    @pytest.mark.parametrize(
        "level_int",
        [logging.DEBUG, logging.INFO, logging.WARNING, logging.ERROR, logging.CRITICAL],
    )
    def test_valid_int_levels(self, level_int):
        assert _validate_level(level_int) == level_int

    def test_invalid_int_raises(self):
        with pytest.raises(ValueError, match="Invalid log level"):
            _validate_level(99)


class TestGenerateLogPath:
    def test_returns_path_with_prefix(self, tmp_path):
        result = generate_log_path(tmp_path)
        assert result.parent == tmp_path
        assert result.name.startswith("tiny_osm-")
        assert result.suffix == ".log"

    def test_custom_prefix(self, tmp_path):
        result = generate_log_path(tmp_path, prefix="myapp")
        assert result.name.startswith("myapp-")


class TestConfigureLogger:
    def test_verbose_true_sets_debug(self):
        import tiny_osm._logging as mod

        configure_logger(verbose=True)
        assert mod._console_handler is not None
        assert mod._console_handler.level == logging.DEBUG

    def test_verbose_false_sets_warning(self):
        import tiny_osm._logging as mod

        configure_logger(verbose=False)
        assert mod._console_handler is not None
        assert mod._console_handler.level == logging.WARNING

    def test_level_overrides_verbose(self):
        import tiny_osm._logging as mod

        configure_logger(verbose=True, level="ERROR")
        assert mod._console_handler is not None
        assert mod._console_handler.level == logging.ERROR

    def test_file_logging(self, tmp_path):
        log_file = tmp_path / "test.log"
        configure_logger(file=log_file)
        assert get_log_file_path() == log_file
        logger.warning("test message")
        assert log_file.read_text().strip().endswith("test message")

    def test_file_creates_parent_dirs(self, tmp_path):
        log_file = tmp_path / "sub" / "dir" / "test.log"
        configure_logger(file=log_file)
        assert log_file.parent.exists()

    def test_file_level(self, tmp_path):
        import tiny_osm._logging as mod

        log_file = tmp_path / "test.log"
        configure_logger(file=log_file, file_level="ERROR")
        assert mod._file_handler is not None
        assert mod._file_handler.level == logging.ERROR

    def test_file_mode_write(self, tmp_path):
        log_file = tmp_path / "test.log"
        log_file.write_text("old content")
        configure_logger(file=log_file, file_mode="w")
        logger.warning("new")
        assert "old content" not in log_file.read_text()

    def test_file_replaces_previous_handler(self, tmp_path):
        log1 = tmp_path / "first.log"
        log2 = tmp_path / "second.log"
        configure_logger(file=log1)
        configure_logger(file=log2)
        assert get_log_file_path() == log2

    def test_file_only_removes_console(self, tmp_path):
        import tiny_osm._logging as mod

        log_file = tmp_path / "test.log"
        configure_logger(file=log_file, file_only=True)
        assert mod._console_handler not in logger.handlers

    def test_console_returns_after_file_only(self, tmp_path):
        import tiny_osm._logging as mod

        configure_logger(file=tmp_path / "test.log", file_only=True)
        configure_logger(verbose=True)
        assert mod._console_handler in logger.handlers

    def test_log_file_is_utf8(self, tmp_path, monkeypatch):
        import io

        import tiny_osm._logging as mod

        # A Windows locale: an unspecified encoding resolves to cp1252.
        monkeypatch.setattr(io, "text_encoding", lambda enc, *_: enc or "cp1252")
        configure_logger(file=tmp_path / "test.log")
        assert mod._file_handler is not None
        assert mod._file_handler.encoding == "utf-8"

    def test_disable_file_logging(self, tmp_path):
        log_file = tmp_path / "test.log"
        configure_logger(file=log_file)
        assert get_log_file_path() is not None
        # Calling without file= removes file handler
        configure_logger(verbose=False)
        assert get_log_file_path() is None


class TestGetLogFilePath:
    def test_none_when_no_file_handler(self):
        assert get_log_file_path() is None

    def test_returns_path_when_active(self, tmp_path):
        log_file = tmp_path / "test.log"
        configure_logger(file=log_file)
        result = get_log_file_path()
        assert result is not None
        assert result == log_file
