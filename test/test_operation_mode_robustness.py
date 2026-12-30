"""Tests checking that errors on a single media, on the db or at startup do not leave
an operation mode stuck."""

import logging
import socket
import sqlite3
import threading
import time
from types import SimpleNamespace

import pytest
from PySide6.QtCore import QObject, QThread
from sqlalchemy import create_engine
from sqlalchemy.exc import OperationalError

from wadas.domain import operation_mode as operation_mode_module
from wadas.domain.animal_detection_mode import AnimalDetectionAndClassificationMode
from wadas.domain.bear_detection_mode import BearDetectionMode
from wadas.domain.camera import Camera, cameras, media_queue
from wadas.domain.custom_classification_mode import CustomClassificationMode
from wadas.domain.database import DataBase
from wadas.domain.detection_event import DetectionEvent
from wadas.domain.ftp_camera import FTPCamera
from wadas.domain.ftps_server import FTPsServer
from wadas.domain.operation_mode import OperationMode
from wadas.domain.test_model_mode import (
    TestModelMode as ModelTestMode,  # Not a test class
)
from wadas.domain.tunnel_mode import TunnelMode
from wadas.domain.utils import get_precise_timestamp

QUEUE_MODES = [
    AnimalDetectionAndClassificationMode,
    CustomClassificationMode,
    BearDetectionMode,
    TunnelMode,
]


@pytest.fixture(autouse=True)
def clean_state(qapp, monkeypatch):
    """Isolate the tests from the module level state.

    qapp is needed as creating QObjects before the QApplication can crash the interpreter."""

    def reset():
        cameras.clear()
        while not media_queue.empty():
            media_queue.get_nowait()
        DataBase.destroy_instance()

    reset()
    monkeypatch.setattr(FTPsServer, "ftps_server", None)
    monkeypatch.setattr(operation_mode_module.FastAPIActuatorServer, "actuator_server", None)
    monkeypatch.setattr(OperationMode, "init_model", lambda self: True)
    # Modes run in a dedicated QThread, while tests call them from the main thread. There, under
    # pytest, QObject.thread() was seen returning None or crashing (PySide6 6.8.0.2).
    no_stop = SimpleNamespace(isInterruptionRequested=lambda: False)
    monkeypatch.setattr(OperationMode, "thread", lambda self: no_stop)
    yield
    reset()


def spy_signals(mode):
    """Collect the signals notifying the end of the run and the errors."""

    finished, errors = [], []
    mode.run_finished.connect(lambda: finished.append(True))
    mode.error_occurred.connect(errors.append)
    return finished, errors


@pytest.mark.parametrize("mode_class", QUEUE_MODES)
def test_failing_media_does_not_stop_the_next_one(mode_class, monkeypatch, caplog):
    mode = mode_class()
    finished, errors = spy_signals(mode)
    processed = []

    def process_media(media):
        if media["media_path"] == "bad.jpg":
            raise ValueError("corrupt file")
        processed.append(media["media_path"])
        mode.process_queue = False

    monkeypatch.setattr(mode, "_process_media", process_media)
    for name in ("bad.jpg", "good.jpg"):
        media_queue.put({"media_path": name, "media_id": "x", "camera_id": "cam"})

    with caplog.at_level(logging.ERROR):
        mode.run()

    assert processed == ["good.jpg"]
    assert "bad.jpg" in caplog.text
    assert finished == [True]
    assert errors == []


@pytest.mark.parametrize("mode_class", QUEUE_MODES)
def test_startup_error_is_reported_and_ends_the_run(mode_class, monkeypatch):
    mode = mode_class()
    finished, errors = spy_signals(mode)
    usb_camera = SimpleNamespace(type=Camera.CameraTypes.USB_CAMERA, stop_thread=False)
    cameras.append(usb_camera)

    def fail():
        raise OSError("port already in use")

    monkeypatch.setattr(mode, "_initialize_cameras", fail)
    mode.run()

    assert finished == [True]
    assert len(errors) == 1 and "port already in use" in errors[0]
    assert usb_camera.stop_thread is True


def test_model_init_failure_ends_the_run(monkeypatch):
    mode = AnimalDetectionAndClassificationMode()
    finished, _ = spy_signals(mode)
    monkeypatch.setattr(mode, "init_model", lambda: False)
    monkeypatch.setattr(mode, "_initialize_cameras", lambda: pytest.fail("cameras started"))
    mode.run()
    assert finished == [True]


@pytest.mark.parametrize("mode_class", QUEUE_MODES)
def test_stop_request_ends_the_run_once(mode_class, monkeypatch):
    mode = mode_class()
    finished, errors = spy_signals(mode)
    monkeypatch.setattr(mode, "_process_media", lambda media: pytest.fail("media processed"))
    media_queue.put({"media_path": "a.jpg", "media_id": "x", "camera_id": "cam"})
    monkeypatch.setattr(
        mode, "thread", lambda: SimpleNamespace(isInterruptionRequested=lambda: True)
    )
    mode.run()
    assert finished == [True]
    assert errors == []


def test_stop_with_real_thread(monkeypatch, qtbot):
    """Same wiring as MainWindow: the thread must terminate after a stop request."""

    monkeypatch.setattr(OperationMode, "thread", QObject.thread)
    mode = AnimalDetectionAndClassificationMode()
    started = threading.Event()
    monkeypatch.setattr(mode, "_initialize_cameras", started.set)
    finished, errors = spy_signals(mode)
    thread = QThread()
    mode.moveToThread(thread)
    thread.started.connect(mode.run)
    mode.run_finished.connect(thread.quit)
    with qtbot.waitSignal(thread.finished, timeout=10000):
        thread.start()
        assert started.wait(5)
        thread.requestInterruption()
    assert thread.wait(5000)
    assert finished == [True]
    assert errors == []


def test_model_mode_stop_with_real_thread(monkeypatch, qtbot):
    """Stop interrupts a video in progress, and run_finished comes after the processing."""

    monkeypatch.setattr(OperationMode, "thread", QObject.thread)
    mode = ModelTestMode()
    mode.file_path = "a.mp4"
    started, events = threading.Event(), []

    def process_video(path, save, stop_requested):
        """Endless video without animals."""

        while not stop_requested():
            started.set()
            time.sleep(0.01)
        events.append("processing ended")
        return iter(())

    mode.ai_model = SimpleNamespace(process_video=process_video)
    mode.run_finished.connect(lambda: events.append("run_finished"))
    thread = QThread()
    mode.moveToThread(thread)
    thread.started.connect(mode.run)
    mode.run_finished.connect(thread.quit)
    with qtbot.waitSignal(thread.finished, timeout=10000):
        thread.start()
        assert started.wait(5)
        thread.requestInterruption()
    assert thread.wait(5000)
    assert events == ["processing ended", "run_finished"]


def test_cleanup_error_does_not_prevent_run_finished(monkeypatch):
    mode = AnimalDetectionAndClassificationMode()
    finished, _ = spy_signals(mode)
    stopped = []

    def fail():
        raise RuntimeError("cannot stop")

    monkeypatch.setattr(mode, "stop_ftp_server", fail)
    monkeypatch.setattr(mode, "stop_actuator_server", lambda: stopped.append(True))
    mode.execution_completed()
    assert stopped == [True]
    assert finished == [True]


def test_busy_ftps_port(tmp_path, monkeypatch):
    """A real port conflict must end the run instead of leaving it stuck."""

    with socket.socket() as busy:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            busy.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        busy.bind(("127.0.0.1", 0))
        busy.listen()
        server = FTPsServer(
            "127.0.0.1", busy.getsockname()[1], [], 5, 5, "cert.pem", "key.pem", str(tmp_path)
        )
        monkeypatch.setattr(FTPsServer, "ftps_server", server)
        cameras.append(SimpleNamespace(type=Camera.CameraTypes.FTP_CAMERA, enabled=True, id="cam"))
        mode = AnimalDetectionAndClassificationMode()
        finished, errors = spy_signals(mode)
        mode.run()

    assert finished == [True]
    assert len(errors) == 1


@pytest.fixture
def sqlite_db(tmp_path):
    db_file = tmp_path / "wadas_test.db"
    assert DataBase.initialize(DataBase.DBTypes.SQLITE, str(db_file), None, "", "")
    assert DataBase.get_instance().create_database()
    # Do not wait for the default 5 seconds on a locked db
    DataBase.wadas_db_engine.dispose()
    DataBase.wadas_db_engine = make_short_timeout_engine(db_file)
    camera = FTPCamera("cam", str(tmp_path))
    DataBase.insert_into_db(camera)
    camera.actuators = []
    cameras.append(camera)
    yield db_file


def make_short_timeout_engine(db_file):
    return create_engine(f"sqlite:///{db_file}", connect_args={"timeout": 0.1})


def make_event():
    return DetectionEvent(
        "cam",
        get_precise_timestamp(),
        "original.jpg",
        "detection.jpg",
        {"detections": None, "count": 1},
        False,
    )


def test_locked_db_insert_fails_without_raising(sqlite_db):
    locker = sqlite3.connect(sqlite_db)
    try:
        locker.execute("BEGIN EXCLUSIVE")
        assert DataBase.insert_into_db(make_event()) is False
        DataBase.get_instance().update_detection_event(make_event())
    finally:
        locker.rollback()
        locker.close()
    # The db is usable again once unlocked
    assert DataBase.insert_into_db(make_event()) is True


def test_locked_db_does_not_prevent_notification_and_actuation(sqlite_db, monkeypatch, caplog):
    mode = AnimalDetectionAndClassificationMode(classification=False)
    mode.is_notifier_enabled = True
    mode.ai_model = SimpleNamespace(
        process_image=lambda path, save: ({"detections": None, "count": 1}, "detection.jpg")
    )
    notified, actuated = [], []
    monkeypatch.setattr(mode, "send_notification", lambda event, msg: notified.append(event))

    actuator = SimpleNamespace(id="act", enabled=True, actuate=actuated.append)
    cameras[0].actuators = [actuator]
    monkeypatch.setattr("wadas.domain.animal_detection_mode.is_image", lambda path: True)
    monkeypatch.setattr(operation_mode_module, "is_image", lambda path: True)

    locker = sqlite3.connect(sqlite_db)
    try:
        locker.execute("BEGIN EXCLUSIVE")
        with caplog.at_level(logging.ERROR):
            mode._process_media({"media_path": "a.jpg", "media_id": "x", "camera_id": "cam"})
    finally:
        locker.rollback()
        locker.close()

    assert len(notified) == 1
    assert len(actuated) == 1
    assert "DetectionEvent not saved into db" in caplog.text
    assert "ActuationEvent not saved into db" in caplog.text


class FakeEngine:
    """Engine whose connection fails when requested."""

    def __init__(self, fails):
        self.fails = fails

    def connect(self):
        if self.fails:
            raise OperationalError("SELECT 1", {}, Exception("server has gone away"))
        return self

    invalidated = False

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def dispose(self):
        pass


@pytest.mark.parametrize("db_type", [DataBase.DBTypes.MYSQL, DataBase.DBTypes.MARIADB])
@pytest.mark.parametrize("failures, connected", [(1, True), (3, True), (100, False)])
def test_create_session_verifies_the_new_engine(monkeypatch, db_type, failures, connected):
    attempts = []

    def fake_create_engine(*args, **kwargs):
        attempts.append(kwargs)
        return FakeEngine(fails=len(attempts) <= failures)

    monkeypatch.setattr("wadas.domain.database.create_engine", fake_create_engine)
    monkeypatch.setattr(
        DataBase,
        "wadas_db",
        SimpleNamespace(type=db_type, enabled=True, get_connection_string=lambda: "unused"),
    )
    session = DataBase.create_session()
    assert (session is not None) is connected
    assert len(attempts) == min(failures, DataBase.max_reconn_retries) + 1
