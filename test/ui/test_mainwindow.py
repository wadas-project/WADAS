import logging
import threading
import time
from unittest.mock import MagicMock

import pytest

from wadas.domain.operation_mode import OperationMode
from wadas.domain.test_model_mode import (
    TestModelMode as ModelTestMode,  # Not a test class
)
from wadas.ui.error_message_dialog import WADASErrorMessage
from wadas.ui.mainwindow import MainWindow


@pytest.fixture
def mock_mainwindow_dependencies(monkeypatch):
    """Mock dependencies for MainWindow."""
    # Mock QSettings to avoid reading/writing real config
    mock_settings_instance = MagicMock()
    mock_settings_instance.value.return_value = None

    mock_settings_cls = MagicMock()
    mock_settings_cls.return_value = mock_settings_instance
    mock_settings_cls.IniFormat = 1

    monkeypatch.setattr("wadas.ui.mainwindow.QSettings", mock_settings_cls)

    # Mock RotatingFileHandler to avoid creating log files
    mock_file_handler = MagicMock()
    mock_file_handler.level = logging.INFO
    mock_file_handler_cls = MagicMock(return_value=mock_file_handler)
    monkeypatch.setattr("wadas.ui.mainwindow.RotatingFileHandler", mock_file_handler_cls)

    # Mock QTextEditLogger
    mock_text_logger = MagicMock()
    mock_text_logger.level = logging.INFO
    mock_text_logger_cls = MagicMock(return_value=mock_text_logger)
    monkeypatch.setattr("wadas.ui.mainwindow.QTextEditLogger", mock_text_logger_cls)

    # Mock other loggers
    monkeypatch.setattr("wadas.ui.mainwindow.initialize_fpts_logger", MagicMock())
    monkeypatch.setattr("wadas.ui.mainwindow.initialize_asyncio_logger", MagicMock())

    # Mock methods that show dialogs
    monkeypatch.setattr(MainWindow, "show_terms_n_conditions", MagicMock())
    monkeypatch.setattr(MainWindow, "check_wadas_runtime_library_version", MagicMock())

    # Mock keyring
    monkeypatch.setattr("wadas.ui.mainwindow.keyring", MagicMock())


def test_mainwindow_initialization(qtbot, mock_mainwindow_dependencies, mock_notifier_state):
    """Test that MainWindow initializes correctly."""
    window = MainWindow()
    qtbot.addWidget(window)

    # Check title contains version (checking if default_window_title is set correctly)
    assert "WADAS" in window.windowTitle()

    # Check if log widget is present
    assert window.ui.plainTextEdit_log is not None

    # Check if actions are connected
    assert window.ui.actionSelect_Mode is not None


def test_mainwindow_title_update(qtbot, mock_mainwindow_dependencies, mock_notifier_state):
    """Test that setting project name updates the title."""
    window = MainWindow()
    qtbot.addWidget(window)

    window.set_mainwindow_title("MyProject")
    assert "MyProject" in window.windowTitle()


def test_mainwindow_actions_enabled(qtbot, mock_mainwindow_dependencies, mock_notifier_state):
    """Test that certain actions are enabled/disabled by default."""
    window = MainWindow()
    qtbot.addWidget(window)

    # Run/Stop should be disabled/enabled based on state?
    # By default, Run is disabled because no mode is selected.
    assert window.ui.actionRun.isEnabled() is False
    assert window.ui.actionStop.isEnabled() is False


def test_interrupt_without_run(qtbot, mock_mainwindow_dependencies, mock_notifier_state):
    """Test that there is nothing to interrupt before the first run."""
    window = MainWindow()
    qtbot.addWidget(window)

    assert window.is_run_in_progress() is False
    window.interrupt_thread()


def test_new_run_refused_until_previous_ends(
    qtbot, mock_mainwindow_dependencies, mock_notifier_state, monkeypatch
):
    """Test Run, Run again while in progress, Stop and Run again, with real threads."""
    started, release = threading.Event(), threading.Event()

    def process_input(mode):
        """Keep working after the stop request, until released."""
        started.set()
        while not (mode.check_for_termination_requests() and release.is_set()):
            time.sleep(0.01)

    monkeypatch.setattr(ModelTestMode, "_process_input", process_input)
    monkeypatch.setattr(OperationMode, "cur_operation_mode", None)
    monkeypatch.setattr(
        OperationMode, "cur_operation_mode_type", OperationMode.OperationModeTypes.TestModelMode
    )
    monkeypatch.setattr(MainWindow, "check_models", lambda self: True)
    monkeypatch.setattr(MainWindow, "check_notification_enablement", lambda self: True)
    monkeypatch.setattr(
        MainWindow, "test_model_mode_input_dialog", lambda self: ("", "a.jpg", False)
    )
    window = MainWindow()
    qtbot.addWidget(window)

    try:
        window.run()
        assert started.wait(5)
        first_mode, first_thread = OperationMode.cur_operation_mode, window.thread
        assert window.is_run_in_progress() is True

        # Neither while running nor while stopping a new run can replace the current one
        window.run()
        window.interrupt_thread()
        window.run()
        assert OperationMode.cur_operation_mode is first_mode
        assert window.thread is first_thread
        assert window.ui.actionRun.isEnabled() is False

        release.set()
        qtbot.waitUntil(lambda: not window.is_run_in_progress(), timeout=5000)
        qtbot.waitUntil(window.ui.actionRun.isEnabled, timeout=5000)
        window.interrupt_thread()  # Already ended: no effect

        started.clear()
        window.run()
        assert started.wait(5)
        assert window.thread is not first_thread
        assert window.is_run_in_progress() is True
    finally:
        release.set()
        window.interrupt_thread()
        qtbot.waitUntil(lambda: not window.is_run_in_progress(), timeout=5000)


@pytest.mark.parametrize("valid_telegram", [True, False])
def test_missing_telegram_credentials_message(
    qtbot, mock_mainwindow_dependencies, mock_notifier_state, monkeypatch, valid_telegram
):
    """Test that the user is informed when Telegram credentials are missing."""
    shown = []
    monkeypatch.setattr(
        WADASErrorMessage, "exec", lambda self: shown.append((self.windowTitle(), self.text()))
    )
    window = MainWindow()
    qtbot.addWidget(window)
    window.load_status = {
        "valid_email_keyring": True,
        "valid_ftp_keyring": True,
        "valid_whatsapp_keyring": True,
        "valid_telegram_keyring": valid_telegram,
    }
    window.check_keyrings_status()

    if valid_telegram:
        assert shown == []
    else:
        assert len(shown) == 1
        title, text = shown[0]
        assert "Telegram" in title
        assert "register or login" in text
