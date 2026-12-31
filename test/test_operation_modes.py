"""White box tests for each function of the operation mode classes.

AI models, servers, db, notifiers and network are replaced by test doubles. Behaviour in case of
errors with real db, port and thread is covered by test_operation_mode_robustness.py.
"""

import io
import logging
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock

import numpy as np
import pytest
import requests
from PIL import Image

from wadas.ai.object_counter import TrackingRegion
from wadas.domain import operation_mode as om
from wadas.domain import test_model_mode as tmm
from wadas.domain import tunnel_mode as tm
from wadas.domain.actuator import Actuator
from wadas.domain.ai_model import AiModel
from wadas.domain.animal_detection_mode import AnimalDetectionAndClassificationMode
from wadas.domain.bear_detection_mode import BearDetectionMode
from wadas.domain.camera import Camera, cameras, media_queue
from wadas.domain.custom_classification_mode import CustomClassificationMode
from wadas.domain.detection_event import DetectionEvent
from wadas.domain.operation_mode import OperationMode
from wadas.domain.test_model_mode import (
    TestModelMode as ModelTestMode,  # Not a test class
)
from wadas.domain.tunnel import Tunnel
from wadas.domain.tunnel_mode import TunnelMode

ModeTypes = OperationMode.OperationModeTypes
SIGNALS = (
    "update_image",
    "update_actuator_status",
    "update_info",
    "run_finished",
    "run_progress",
    "play_video",
    "error_occurred",
    "update_tunnel_counter",
)
BEAR = {"id": 1, "classification": ["bear", 0.9], "xyxy": [0, 0, 1, 1]}
WOLF = {"id": 2, "classification": ["wolf", 0.8], "xyxy": [0, 0, 1, 1]}


@pytest.fixture(autouse=True)
def doubles(qapp, monkeypatch, tmp_path):
    """Reset module level state and replace external collaborators.

    qapp is needed as creating QObjects before the QApplication can crash the interpreter."""

    def reset():
        cameras.clear()
        while not media_queue.empty():
            media_queue.get_nowait()

    reset()
    monkeypatch.chdir(tmp_path)
    db = MagicMock()
    db.insert_into_db.return_value = True
    ftps, actuator_server, send = MagicMock(), MagicMock(), MagicMock()
    monkeypatch.setattr(om.DataBase, "get_enabled_db", lambda: db)
    monkeypatch.setattr(om.FTPsServer, "ftps_server", ftps)
    monkeypatch.setattr(om.FastAPIActuatorServer, "actuator_server", actuator_server)
    monkeypatch.setattr(om, "initialize_fastapi_logger", MagicMock())
    monkeypatch.setattr(om.Notifier, "send_notifications", send)
    # Modes run in a dedicated QThread, while tests call them from the main thread. There, under
    # pytest, QObject.thread() was seen returning None or crashing (PySide6 6.8.0.2).
    no_stop = SimpleNamespace(isInterruptionRequested=lambda: False)
    monkeypatch.setattr(OperationMode, "thread", lambda self: no_stop)
    monkeypatch.setattr(Actuator, "actuators", {})
    monkeypatch.setattr(Tunnel, "tunnels", [])
    for option in ("original", "detection", "classification"):
        monkeypatch.setattr(OperationMode, f"enforce_privacy_remove_{option}_img", False)
    yield SimpleNamespace(db=db, ftps=ftps, actuator_server=actuator_server, send=send)
    reset()


def record(mode):
    """Return a list filled with (signal name, *args) at each emission."""

    emitted = []
    for name in SIGNALS:
        getattr(mode, name).connect(lambda *args, name=name: emitted.append((name, *args)))
    return emitted


def request_stop(mode, monkeypatch, requested=True):
    monkeypatch.setattr(
        mode, "thread", lambda: SimpleNamespace(isInterruptionRequested=lambda: requested)
    )


def make_camera(camera_id="cam", usb=False, enabled=True, actuators=()):
    camera_type = Camera.CameraTypes.USB_CAMERA if usb else Camera.CameraTypes.FTP_CAMERA
    return SimpleNamespace(
        id=camera_id,
        type=camera_type,
        enabled=enabled,
        actuators=list(actuators),
        stop_thread=None,
        run=MagicMock(return_value="camera thread"),
    )


def make_actuator(actuator_id="act", enabled=True):
    return SimpleNamespace(id=actuator_id, enabled=enabled, actuate=MagicMock())


def detections(count=1):
    return {"detections": SimpleNamespace(xyxy=[[0, 0, 1, 1]] * count), "count": count}


def media(path="a.jpg", camera_id="cam"):
    return {"media_path": path, "media_id": "x", "camera_id": camera_id}


def make_event(**kwargs):
    values = {
        "camera_id": "cam",
        "time_stamp": "now",
        "original_media": "original.jpg",
        "detection_media_path": "detection.jpg",
        "detected_animals": detections(),
    }
    return DetectionEvent(**{**values, **kwargs})


# ---------------------------------------------------------------- constructors


@pytest.mark.parametrize(
    "factory, mode_type, classification",
    [
        (
            AnimalDetectionAndClassificationMode,
            ModeTypes.AnimalDetectionAndClassificationMode,
            True,
        ),
        (
            lambda: AnimalDetectionAndClassificationMode(classification=False),
            ModeTypes.AnimalDetectionMode,
            False,
        ),
        (CustomClassificationMode, ModeTypes.CustomSpeciesClassificationMode, True),
        (BearDetectionMode, ModeTypes.BearDetectionMode, True),
        (TunnelMode, ModeTypes.TunnelMode, False),
        (ModelTestMode, ModeTypes.TestModelMode, False),
    ],
)
def test_init(factory, mode_type, classification):
    mode = factory()
    assert mode.type == mode_type
    assert mode.enable_classification is classification
    assert mode.ai_model is None
    if mode_type != ModeTypes.TestModelMode:
        assert mode.process_queue is True


def test_init_target_species():
    assert CustomClassificationMode(["wolf"]).custom_target_species == ["wolf"]
    assert BearDetectionMode().custom_target_species == ["bear"]


# ---------------------------------------------------------------- OperationMode: startup


def test_init_model(monkeypatch):
    ai_model = MagicMock()
    monkeypatch.setattr(om, "AiModel", ai_model)
    mode = OperationMode()
    assert mode.init_model() is True
    assert mode.ai_model is ai_model.return_value
    # Already initialized: not created again
    assert mode.init_model() is True
    ai_model.assert_called_once()


def test_init_model_failure(monkeypatch):
    monkeypatch.setattr(om, "AiModel", MagicMock(side_effect=RuntimeError("no model")))
    mode = OperationMode()
    emitted = record(mode)
    assert mode.init_model() is False
    assert emitted == [("error_occurred", "no model")]


def test_initialize_cameras(doubles):
    usb, usb_off = make_camera("usb", usb=True), make_camera("off", usb=True, enabled=False)
    cameras.extend([usb, usb_off, make_camera("ftp1"), make_camera("ftp2")])
    mode = OperationMode()
    mode._initialize_cameras()
    assert mode.camera_thread == ["camera thread"]
    assert usb.stop_thread is False
    usb_off.run.assert_not_called()
    # A single server is shared by all the FTP cameras
    doubles.ftps.run.assert_called_once()
    assert mode.ftp_thread is doubles.ftps.run.return_value


def test_initialize_cameras_ftp_disabled(doubles):
    cameras.append(make_camera(enabled=False))
    mode = OperationMode()
    mode._initialize_cameras()
    doubles.ftps.run.assert_not_called()
    assert mode.ftp_thread is None


@pytest.mark.parametrize(
    "model_ok, stop, expected", [(True, False, True), (False, False, False), (True, True, False)]
)
def test_initialize_processes(monkeypatch, model_ok, stop, expected):
    mode = OperationMode()
    calls = []
    monkeypatch.setattr(mode, "init_model", lambda: model_ok)
    monkeypatch.setattr(mode, "check_for_termination_requests", lambda: stop)
    monkeypatch.setattr(mode, "_initialize_cameras", lambda: calls.append("cameras"))
    monkeypatch.setattr(mode, "start_actuator_server", lambda: calls.append("actuators"))
    assert mode._initialize_processes() is expected
    assert calls == (["cameras", "actuators"] if expected else [])


@pytest.mark.parametrize("has_actuators", [True, False])
def test_start_actuator_server(monkeypatch, doubles, has_actuators):
    mode = OperationMode()
    monkeypatch.setattr(mode, "start_update_actuators_thread", lambda: "view thread")
    monkeypatch.setattr(Actuator, "actuators", {"act": object()} if has_actuators else {})
    mode.start_actuator_server()
    if has_actuators:
        assert mode.actuators_server_thread is doubles.actuator_server.run.return_value
        assert mode.actuators_view_thread == "view thread"
    else:
        doubles.actuator_server.run.assert_not_called()
        assert mode.actuators_server_thread is None


def test_start_and_stop_update_actuators_thread(monkeypatch):
    mode = OperationMode()
    running, release = threading.Event(), threading.Event()

    def wait_for_release():
        running.set()
        release.wait(5)

    monkeypatch.setattr(mode, "_scheduled_update_actuators_trigger", wait_for_release)
    mode.actuators_view_thread = mode.start_update_actuators_thread()
    assert running.wait(5)
    release.set()
    mode.stop_update_actuators_thread()
    assert mode.flag_stop_update_actuators_thread is True
    assert not mode.actuators_view_thread.is_alive()


def test_stop_update_actuators_thread_not_started():
    mode = OperationMode()
    mode.stop_update_actuators_thread()
    assert mode.flag_stop_update_actuators_thread is True
    assert OperationMode.flag_stop_update_actuators_thread is False  # Next runs not affected


def test_scheduled_update_actuators_trigger(monkeypatch):
    mode = OperationMode()
    emitted, sleeps = record(mode), []

    def sleep(seconds):
        sleeps.append(seconds)
        mode.flag_stop_update_actuators_thread = len(sleeps) == 2

    monkeypatch.setattr(om, "time", SimpleNamespace(sleep=sleep))
    mode._scheduled_update_actuators_trigger()
    assert sleeps == [5, 5]
    assert emitted == [("update_actuator_status",)] * 2


# ---------------------------------------------------------------- OperationMode: stop


def test_ftp_camera_exist():
    mode = OperationMode()
    cameras.append(make_camera(usb=True))
    assert mode.ftp_camera_exist() is False
    cameras.append(make_camera())
    assert mode.ftp_camera_exist() is True


@pytest.mark.parametrize("requested", [True, False])
def test_check_for_termination_requests(monkeypatch, requested):
    mode = TunnelMode()
    emitted, stop = record(mode), MagicMock()
    monkeypatch.setattr(mode, "_stop_processes", stop)
    request_stop(mode, monkeypatch, requested)
    assert mode.check_for_termination_requests() is requested
    assert mode.process_queue is not requested
    assert stop.call_count == int(requested)
    assert emitted == []  # The thread is still running


def test_stop_processes_continues_on_error(monkeypatch, caplog):
    mode = OperationMode()
    calls = []

    def stop_ftp_server():
        raise OSError("cannot stop")

    monkeypatch.setattr(mode, "stop_ftp_server", stop_ftp_server)
    monkeypatch.setattr(mode, "_stop_usb_cameras", lambda: calls.append("usb"))
    monkeypatch.setattr(mode, "stop_actuator_server", lambda: calls.append("actuators"))
    mode._stop_processes()
    assert calls == ["usb", "actuators"]
    assert "stop_ftp_server" in caplog.text


def test_stop_usb_cameras():
    usb, ftp = make_camera(usb=True), make_camera()
    cameras.extend([usb, ftp])
    OperationMode()._stop_usb_cameras()
    assert usb.stop_thread is True
    assert ftp.stop_thread is None


def test_stop_ftp_server(doubles):
    mode = OperationMode()
    mode.stop_ftp_server()  # Not started: nothing to stop
    doubles.ftps.server.close.assert_not_called()

    mode.ftp_thread = thread = MagicMock()
    mode.stop_ftp_server()
    mode.stop_ftp_server()  # Already stopped
    doubles.ftps.server.close_all.assert_called_once()
    doubles.ftps.server.close.assert_called_once()
    thread.join.assert_called_once()
    assert mode.ftp_thread is None


def test_stop_actuator_server(doubles):
    mode = OperationMode()
    mode.stop_actuator_server()  # Not started: nothing to stop
    doubles.actuator_server.stop.assert_not_called()

    mode.actuators_server_thread = thread = MagicMock()
    mode.actuators_view_thread = view_thread = MagicMock()
    mode.stop_actuator_server()
    mode.stop_actuator_server()  # Already stopped
    doubles.actuator_server.stop.assert_called_once()
    thread.join.assert_called_once()
    view_thread.join.assert_called_once()
    assert mode.actuators_server_thread is None


def test_execution_completed_emits_once_after_stopping(monkeypatch):
    mode = OperationMode()
    order = []
    monkeypatch.setattr(mode, "_stop_processes", lambda: order.append("stop"))
    mode.run_finished.connect(lambda: order.append("finished"))
    mode.execution_completed()
    assert order == ["stop", "finished"]
    mode.execution_completed()
    assert order.count("finished") == 1


# ---------------------------------------------------------------- OperationMode: processing


def test_run_processing_loop(monkeypatch):
    mode = TunnelMode()
    emitted, processed = record(mode), []

    def process(cur_media):
        processed.append(cur_media["media_path"])
        mode.process_queue = len(processed) < 2

    monkeypatch.setattr(mode, "_initialize_processes", lambda: True)
    monkeypatch.setattr(mode, "_process_media", process)
    for path in ("1.mp4", "2.mp4", "3.mp4"):
        media_queue.put(media(path))
    mode._run_processing_loop()
    assert processed == ["1.mp4", "2.mp4"]
    assert emitted == [("run_finished",)]


def test_run_processing_loop_empty_queue(monkeypatch):
    mode = TunnelMode()
    monkeypatch.setattr(mode, "_initialize_processes", lambda: True)
    monkeypatch.setattr(mode, "_process_media", lambda cur_media: pytest.fail("no media expected"))
    monkeypatch.setattr(
        mode, "check_for_termination_requests", MagicMock(side_effect=[False, True])
    )
    emitted = record(mode)
    mode._run_processing_loop()
    assert emitted == [("run_finished",)]


def test_run_processing_loop_not_initialized(monkeypatch):
    mode = TunnelMode()
    monkeypatch.setattr(mode, "_initialize_processes", lambda: False)
    media_queue.put(media())
    emitted = record(mode)
    mode._run_processing_loop()
    assert emitted == [("run_finished",)]
    assert media_queue.qsize() == 1


def test_process_media_must_be_implemented():
    with pytest.raises(NotImplementedError):
        OperationMode()._process_media(media())


@pytest.mark.parametrize(
    "mode_class",
    [AnimalDetectionAndClassificationMode, CustomClassificationMode, BearDetectionMode, TunnelMode],
)
def test_run_uses_processing_loop(monkeypatch, mode_class):
    mode, loop = mode_class(), MagicMock()
    monkeypatch.setattr(mode, "_run_processing_loop", loop)
    mode.run()
    loop.assert_called_once_with()


def test_save_event(monkeypatch, doubles, caplog):
    mode, event = OperationMode(), make_event()
    with caplog.at_level(logging.ERROR):
        mode._save_event(event)
        assert caplog.text == ""
        doubles.db.insert_into_db.return_value = False
        mode._save_event(event)
        assert "DetectionEvent not saved into db" in caplog.text
        caplog.clear()
        monkeypatch.setattr(om.DataBase, "get_enabled_db", lambda: None)
        mode._save_event(event)
        assert caplog.text == ""
    assert doubles.db.insert_into_db.call_count == 2


@pytest.mark.parametrize("classification", [True, False])
def test_detect_image(monkeypatch, doubles, classification):
    mode = AnimalDetectionAndClassificationMode(classification)
    results = detections()
    mode.ai_model = MagicMock()
    mode.ai_model.process_image.return_value = (results, "detected.jpg")
    classify = MagicMock()
    monkeypatch.setattr(mode, "_classify", classify)
    event = mode._detect(media())
    assert (event.camera_id, event.original_image) == ("cam", "a.jpg")
    assert event.detection_media_path == mode.last_detection == "detected.jpg"
    assert event.detected_animals is results
    assert event.classification is classification
    doubles.db.insert_into_db.assert_called_once_with(event)
    assert classify.call_count == int(classification)


def test_detect_image_no_animals(doubles):
    mode = AnimalDetectionAndClassificationMode()
    mode.ai_model = MagicMock()
    mode.ai_model.process_image.return_value = (None, None)
    assert mode._detect(media()) is None
    doubles.db.insert_into_db.assert_not_called()


@pytest.mark.parametrize("classification", [True, False])
def test_detect_video(doubles, classification):
    mode = AnimalDetectionAndClassificationMode(classification)
    mode.is_notifier_enabled = True
    mode.ai_model = MagicMock()
    frames = [[{"id": 1}, {"id": 2}], [{"id": 1}, {"id": None}]]
    mode.ai_model.process_video_offline.return_value = (frames, "out.mp4", "snapshot.jpg", 2)
    mode.ai_model.classification_from_video_tracking.return_value = [BEAR, WOLF]
    event = mode._detect(media("a.mp4"))
    mode.ai_model.process_video_offline.assert_called_once_with(
        video_path="a.mp4",
        classification=classification,
        save_processed_video=True,
        save_snapshot=True,
        snapshot_species=None,
    )
    assert event.detected_animals["count"] == 2
    assert event.detection_media_path == ("" if classification else "out.mp4")
    assert event.classification_media_path == ("out.mp4" if classification else "")
    assert event.classified_animals == [BEAR, WOLF]
    assert event.preview_image == "snapshot.jpg"
    assert mode.last_detection == "out.mp4"
    assert mode.last_classified_animals_str == "bear, wolf"
    doubles.db.insert_into_db.assert_called_once_with(event)


def test_detect_video_without_output(doubles):
    mode = AnimalDetectionAndClassificationMode()
    mode.ai_model = MagicMock()
    mode.ai_model.process_video_offline.return_value = ([], "", "", 0)
    assert mode._detect(media("a.mp4")) is None
    doubles.db.insert_into_db.assert_not_called()


@pytest.mark.parametrize(
    "animals, expected",
    [
        ([], ""),
        ([BEAR, {"classification": []}, {}, WOLF], "bear, wolf"),
        ([{"classification": ["x" * 100, 1]}], "x" * 100),
        ([{"classification": ["x" * 101, 1]}], "x" * 100 + "..."),
    ],
)
def test_format_classified_animals_string(animals, expected):
    mode = OperationMode()
    mode._format_classified_animals_string(animals)
    assert mode.last_classified_animals_str == expected


def test_classify(doubles):
    mode, event = OperationMode(), make_event()
    mode.ai_model = MagicMock()
    mode.ai_model.classify.return_value = ("classified.jpg", [BEAR])
    mode._classify(event)
    mode.ai_model.classify.assert_called_once_with("original.jpg", event.detected_animals)
    assert event.classified_animals == [BEAR]
    assert event.classification_media_path == mode.last_detection == "classified.jpg"
    assert mode.last_classified_animals_str == "bear"
    doubles.db.update_detection_event.assert_called_once_with(event)


def test_classify_without_db(monkeypatch):
    monkeypatch.setattr(om.DataBase, "get_enabled_db", lambda: None)
    mode, event = OperationMode(), make_event()
    mode.ai_model = MagicMock()
    mode.ai_model.classify.return_value = ("classified.jpg", [BEAR])
    mode._classify(event)
    assert event.classified_animals == [BEAR]


@pytest.mark.parametrize("count, calls", [(0, 0), (1, 1)])
def test_classify_nothing(doubles, count, calls):
    """Either no detections to classify, or nothing above the threshold."""

    mode, event = OperationMode(), make_event(detected_animals=detections(count))
    mode.ai_model = MagicMock()
    mode.ai_model.classify.return_value = ("", [])
    mode._classify(event)
    assert mode.ai_model.classify.call_count == calls
    assert event.classification_media_path is None
    doubles.db.update_detection_event.assert_not_called()


@pytest.mark.parametrize(
    "classification, detected, classified, expected",
    [
        (False, "d.jpg", None, [("update_image", "d.jpg"), ("update_info",)]),
        (False, "d.mp4", None, [("play_video", "d.mp4"), ("update_info",)]),
        (True, "d.jpg", "c.jpg", [("update_image", "c.jpg"), ("update_info",)]),
        (True, "", "c.mp4", [("play_video", "c.mp4"), ("update_info",)]),
        (True, "d.jpg", None, [("update_info",)]),
    ],
)
def test_show_processed_results(classification, detected, classified, expected):
    mode = AnimalDetectionAndClassificationMode(classification)
    emitted = record(mode)
    mode._show_processed_results(
        make_event(detection_media_path=detected, classification_media_path=classified)
    )
    assert emitted == expected


def test_show_processed_results_without_event():
    mode = OperationMode()
    emitted = record(mode)
    mode._show_processed_results(None)
    assert emitted == []


def test_send_notification(doubles):
    event = make_event()
    OperationMode().send_notification(event, "message")
    doubles.send.assert_called_once_with(event, "message")


def test_actuate(doubles):
    other, enabled, disabled = make_actuator("o"), make_actuator("e"), make_actuator("d", False)
    cameras.extend(
        [make_camera("other", actuators=[other]), make_camera("cam", actuators=[enabled, disabled])]
    )
    event = make_event()
    OperationMode().actuate(event)
    other.actuate.assert_not_called()
    disabled.actuate.assert_not_called()
    enabled.actuate.assert_called_once()
    actuation_event = enabled.actuate.call_args.args[0]
    assert actuation_event.actuator_id == "e"
    assert actuation_event.detection_event is event
    doubles.db.insert_into_db.assert_called_once_with(actuation_event)


def test_actuate_without_cameras(doubles):
    OperationMode().actuate(make_event())
    doubles.db.insert_into_db.assert_not_called()


def test_actuate_unknown_camera(caplog):
    actuator = make_actuator()
    cameras.append(make_camera("other", actuators=[actuator]))
    OperationMode().actuate(make_event(camera_id="removed"))
    actuator.actuate.assert_not_called()
    assert "Camera removed not found" in caplog.text


def test_delete_media(tmp_path):
    file = tmp_path / "a.jpg"
    file.touch()
    OperationMode().delete_media(str(file))
    assert not file.exists()
    OperationMode().delete_media(str(file))  # Missing file is ignored


@pytest.mark.parametrize(
    "error, message",
    [
        (FileNotFoundError, "does not exist"),
        (PermissionError, "No permission to delete"),
        (OSError, "OS Error deleting file"),
    ],
)
def test_delete_media_errors(tmp_path, monkeypatch, caplog, error, message):
    file = tmp_path / "a.jpg"
    file.touch()
    with monkeypatch.context() as patch:
        patch.setattr(om.os, "remove", MagicMock(side_effect=error))
        OperationMode().delete_media(str(file))
    assert message in caplog.text


@pytest.mark.parametrize("classification", [True, False])
@pytest.mark.parametrize("option", [None, "original", "detection", "classification"])
def test_enforce_privacy(tmp_path, monkeypatch, option, classification):
    files = {name: tmp_path / f"{name}.jpg" for name in ("original", "detection", "classification")}
    for file in files.values():
        file.touch()
    if option:
        monkeypatch.setattr(OperationMode, f"enforce_privacy_remove_{option}_img", True)
    AnimalDetectionAndClassificationMode(classification).enforce_privacy(
        make_event(
            original_media=str(files["original"]),
            detection_media_path=str(files["detection"]),
            classification_media_path=str(files["classification"]),
        )
    )
    # Without classification only the original image can be removed
    removed = {option} if option == "original" or (option and classification) else set()
    assert {name for name, file in files.items() if not file.exists()} == removed


# ---------------------------------------------------------------- _process_media


@pytest.fixture
def spied(monkeypatch):
    """Return a function replacing the collaborators of _process_media with mocks."""

    def spy(mode, event, species=""):
        calls = MagicMock()
        calls._detect.return_value = event
        for name in (
            "_detect",
            "send_notification",
            "actuate",
            "enforce_privacy",
            "_show_processed_results",
        ):
            monkeypatch.setattr(mode, name, getattr(calls, name))
        mode.last_classified_animals_str = species
        return calls

    return spy


@pytest.mark.parametrize(
    "classification, classified, message, privacy",
    [
        (False, None, "WADAS has detected an animal from camera cam!", 0),
        (True, "c.jpg", "WADAS has classified 'bear' animal from camera cam!", 0),
        (True, None, "WADAS has detected but not classified any animal from camera cam", 1),
    ],
)
@pytest.mark.parametrize("notifier", [True, False])
def test_animal_detection_process_media(
    spied, classification, classified, message, privacy, notifier
):
    mode = AnimalDetectionAndClassificationMode(classification)
    mode.is_notifier_enabled = notifier
    event = make_event(classification_media_path=classified)
    calls = spied(mode, event, "bear")
    mode._process_media(media())
    if notifier:
        calls.send_notification.assert_called_once_with(event, message)
    else:
        calls.send_notification.assert_not_called()
    calls.actuate.assert_called_once_with(event)
    calls._show_processed_results.assert_called_once_with(event)
    assert calls.enforce_privacy.call_count == privacy


@pytest.mark.parametrize("mode_class", [AnimalDetectionAndClassificationMode, BearDetectionMode])
@pytest.mark.parametrize("path, detected", [("a.jpg", 1), ("a.mp4", 1), ("a.txt", 0)])
def test_process_media_without_animals(spied, mode_class, path, detected):
    mode = mode_class()
    calls = spied(mode, None)
    mode._process_media(media(path))
    assert calls._detect.call_count == detected
    calls.send_notification.assert_not_called()
    calls.actuate.assert_not_called()


@pytest.mark.parametrize(
    "factory", [BearDetectionMode, lambda: CustomClassificationMode(["lynx", "bear"])]
)
def test_custom_process_media_target_found(spied, factory):
    mode = factory()
    event = make_event(classification_media_path="c.jpg", classified_animals=[WOLF, BEAR])
    calls = spied(mode, event, "wolf, bear")
    mode._process_media(media())
    calls.send_notification.assert_called_once_with(
        event, "WADAS has classified 'wolf, bear' animal from camera cam!"
    )
    calls.actuate.assert_called_once_with(event)
    calls._show_processed_results.assert_called_once_with(event)
    calls.enforce_privacy.assert_not_called()


@pytest.mark.parametrize("option", [None, "original", "detection", "classification"])
def test_custom_process_media_target_not_found(spied, monkeypatch, option):
    if option:
        monkeypatch.setattr(OperationMode, f"enforce_privacy_remove_{option}_img", True)
    mode = BearDetectionMode()
    calls = spied(mode, make_event(classification_media_path="c.jpg", classified_animals=[WOLF]))
    mode._process_media(media())
    calls.send_notification.assert_not_called()
    calls.actuate.assert_not_called()
    assert calls.enforce_privacy.call_count == (1 if option else 0)
    assert calls._show_processed_results.call_count == (0 if option else 1)


def test_custom_process_media_not_classified(spied):
    mode, event = BearDetectionMode(), make_event()
    calls = spied(mode, event)
    mode._process_media(media())
    calls.enforce_privacy.assert_called_once_with(event)
    calls.send_notification.assert_not_called()
    calls.actuate.assert_not_called()


# ---------------------------------------------------------------- TunnelMode


def test_tunnel_initialize_processes(monkeypatch):
    mode, initialize = TunnelMode(), MagicMock()
    monkeypatch.setattr(mode, "_initialize_cameras", initialize)
    assert mode._initialize_processes() is True
    initialize.assert_called_once_with()
    assert mode.ai_model is None  # Model is loaded by ObjectCounter


@pytest.mark.parametrize("results", [SimpleNamespace(), SimpleNamespace(detections=None)])
def test_convert_objectcounter_without_detections(results):
    converted = TunnelMode().convert_objectcounter_to_megadetector(results, "img")
    assert len(converted["detections"]) == 0
    assert (converted["img_id"], converted["labels"]) == ("img", [])


def test_convert_objectcounter():
    results = SimpleNamespace(
        detections=SimpleNamespace(xyxy=[[1, 2, 3, 4]], confidence=[0.927], class_id=[0])
    )
    converted = TunnelMode().convert_objectcounter_to_megadetector(results, "img")
    np.testing.assert_array_equal(converted["detections"].xyxy, [[1, 2, 3, 4]])
    np.testing.assert_allclose(converted["detections"].confidence, [0.927], rtol=1e-6)
    assert converted["detections"].class_id.tolist() == [0]
    assert (converted["img_id"], converted["labels"]) == ("img", ["animal 0.93"])


@pytest.fixture
def tunnel(monkeypatch):
    """Tunnel with a different direction for each entrance, and a fake ObjectCounter."""

    tunnel = Tunnel("T1", "cam1", "cam2", TrackingRegion.UP, TrackingRegion.DOWN)
    Tunnel.tunnels.append(tunnel)
    counter = MagicMock()
    monkeypatch.setattr(tm, "ObjectCounter", counter)
    return SimpleNamespace(tunnel=tunnel, counter=counter)


@pytest.mark.parametrize(
    "in_count, out_count, delta, text",
    [
        (2, 0, 2, "Detected animal entering the tunnel: T1!"),
        (0, 1, -1, "Detected animal leaving the tunnel: T1!"),
        (0, 0, 0, "Detected animal in proximity of the tunnel: T1!"),
    ],
)
def test_tunnel_process_media(tunnel, doubles, in_count, out_count, delta, text):
    tunnel.counter.return_value.process_tunnel_mode_video.return_value = {
        "video_path": "out.mp4",
        "snapshot_path": "snapshot.jpg",
        "in_count": in_count,
        "out_count": out_count,
    }
    tunnel.tunnel.counter = 5
    mode = TunnelMode()
    emitted = record(mode)
    mode._process_media(media("a.mp4", "cam1"))

    kwargs = tunnel.counter.call_args.kwargs
    assert kwargs["region"] == TrackingRegion.UP
    assert kwargs["model"] == mode.model_path
    assert kwargs["device"] == AiModel.tunnel_mode_detection_device.upper()
    assert tunnel.tunnel.counter == 5 + delta
    expected = [("play_video", "out.mp4"), ("update_info",)]
    assert emitted == expected + ([("update_tunnel_counter",)] if delta else [])
    doubles.send.assert_called_once()
    event, message = doubles.send.call_args.args
    assert message == text
    assert (event.camera_id, event.original_image) == ("cam1", "a.mp4")
    assert (event.detection_media_path, event.preview_image) == ("out.mp4", "snapshot.jpg")


@pytest.mark.parametrize("results", [None, {"video_path": None}])
def test_tunnel_process_media_without_animals(tunnel, doubles, results):
    tunnel.counter.return_value.process_tunnel_mode_video.return_value = results
    mode = TunnelMode()
    emitted = record(mode)
    mode._process_media(media("a.mp4", "cam1"))
    assert emitted == []
    assert tunnel.tunnel.counter == 0
    doubles.send.assert_not_called()


@pytest.mark.parametrize("path, camera_id", [("a.mp4", "unknown"), ("a.jpg", "cam1")])
def test_tunnel_process_media_skipped(tunnel, path, camera_id):
    TunnelMode()._process_media(media(path, camera_id))
    tunnel.counter.assert_not_called()


def test_tunnel_process_media_disabled_tunnel(tunnel):
    tunnel.tunnel.enabled = False
    TunnelMode()._process_media(media("a.mp4", "cam1"))
    tunnel.counter.assert_not_called()


def test_tunnel_process_media_entrance_2_direction(tunnel):
    tunnel.counter.return_value.process_tunnel_mode_video.return_value = None
    TunnelMode()._process_media(media("a.mp4", "cam2"))
    assert tunnel.counter.call_args.kwargs["region"] == TrackingRegion.DOWN


# ---------------------------------------------------------------- TestModelMode


@pytest.mark.parametrize(
    "path, expected", [("a.mp4", True), ("A.MKV", True), ("a.jpg", False), ("mp4", False)]
)
def test_model_mode_is_video(path, expected):
    assert ModelTestMode().is_video(path) is expected


def png_bytes():
    buffer = io.BytesIO()
    Image.new("RGBA", (4, 4)).save(buffer, "PNG")
    buffer.seek(0)
    return buffer


def test_model_mode_image_to_rgb():
    path = ModelTestMode().image_to_rgb(png_bytes())
    with Image.open(path) as image:
        assert (image.mode, image.size, image.format) == ("RGB", (4, 4), "JPEG")


def test_model_mode_get_image_from_url(monkeypatch):
    response = MagicMock(raw=png_bytes())
    get = MagicMock(return_value=response)
    monkeypatch.setattr(tmm.requests, "get", get)
    path = ModelTestMode()._get_image_from_url("https://example.com/a.png")
    get.assert_called_once_with("https://example.com/a.png", stream=True, timeout=10)
    with Image.open(path) as image:
        assert image.size == (4, 4)


@pytest.mark.parametrize(
    "error, message",
    [
        (requests.exceptions.ConnectionError(), "Failed to connect"),
        (requests.exceptions.Timeout(), "timed out"),
        (requests.exceptions.HTTPError(response=MagicMock(status_code=404)), "HTTP error 404"),
        (requests.exceptions.RequestException(), "Error downloading image"),
    ],
)
def test_model_mode_get_image_from_url_errors(monkeypatch, caplog, error, message):
    monkeypatch.setattr(tmm.requests, "get", MagicMock(side_effect=error))
    assert ModelTestMode()._get_image_from_url("https://example.com/a.png") is None
    assert message in caplog.text


def test_model_mode_get_video_from_url(monkeypatch):
    response = MagicMock()
    response.__enter__.return_value.iter_content.return_value = [b"ab", b"cd"]
    monkeypatch.setattr(tmm.requests, "get", MagicMock(return_value=response))
    path = ModelTestMode()._get_video_from_url("https://example.com/a.mp4?token=1")
    assert path.endswith(".mp4")
    with open(path, "rb") as video:
        assert video.read() == b"abcd"


def test_model_mode_get_video_from_url_error(monkeypatch):
    error = requests.exceptions.ConnectionError()
    monkeypatch.setattr(tmm.requests, "get", MagicMock(side_effect=error))
    assert ModelTestMode()._get_video_from_url("https://example.com/a.mp4") is None


def test_model_mode_process_detected_results_without_animals(doubles):
    mode = ModelTestMode()
    emitted = record(mode)
    mode.process_detected_results("a.jpg", None, None)
    assert emitted == []  # Next video frames still have to be processed
    doubles.send.assert_not_called()


@pytest.mark.parametrize(
    "count, classified, images, text",
    [
        (1, "c.jpg", ["d.jpg", "c.jpg"], "WADAS has classified 'bear' animal from camera c.jpg!"),
        (1, None, ["d.jpg"], ""),
        (0, None, ["d.jpg"], "WADAS has detected an animal!"),
    ],
)
def test_model_mode_process_detected_results(doubles, count, classified, images, text):
    mode = ModelTestMode()
    emitted = record(mode)
    mode.ai_model = MagicMock()
    mode.ai_model.classify.return_value = (classified, [BEAR] if classified else [])
    mode.process_detected_results("a.jpg", detections(count), "d.jpg")
    assert [args[0] for name, *args in emitted if name == "update_image"] == images
    assert doubles.send.call_args.args[1] == text


def test_model_mode_process_video_in_tunnel_mode(monkeypatch):
    counter = MagicMock()
    counter.return_value.process_video_demo.return_value = ["1.jpg", "2.jpg"]
    monkeypatch.setattr(tmm, "ObjectCounter", counter)
    mode = ModelTestMode()
    emitted = record(mode)
    mode.process_video_in_tunnel_mode("model", "a.mp4", TrackingRegion.UP)
    counter.assert_called_once_with(
        show=False, region=TrackingRegion.UP, model="model", classes=[0]
    )
    counter.return_value.process_video_demo.assert_called_once_with("a.mp4", True)
    assert [args[0] for name, *args in emitted if name == "update_image"] == ["1.jpg", "2.jpg"]


def test_model_mode_stop_before_processing(model_mode, monkeypatch):
    request_stop(model_mode.mode, monkeypatch)
    model_mode.mode.file_path = "a.jpg"
    model_mode.mode.run()
    assert model_mode.emitted == [("run_finished",)]
    assert model_mode.calls.mock_calls == []


def test_model_mode_stop_before_classification(monkeypatch, doubles):
    mode = ModelTestMode()
    mode.ai_model = MagicMock()
    request_stop(mode, monkeypatch)
    mode.process_detected_results("a.jpg", detections(), "d.jpg")
    mode.ai_model.classify.assert_not_called()
    doubles.send.assert_not_called()


def test_model_mode_stop_tunnel_video(monkeypatch):
    counter = MagicMock()
    counter.return_value.process_video_demo.return_value = ["1.jpg", "2.jpg", "3.jpg"]
    monkeypatch.setattr(tmm, "ObjectCounter", counter)
    mode = ModelTestMode()
    emitted = record(mode)
    monkeypatch.setattr(
        mode, "check_for_termination_requests", MagicMock(side_effect=[False, True])
    )
    mode.process_video_in_tunnel_mode("model", "a.mp4", TrackingRegion.UP)
    assert emitted == [("update_image", "1.jpg"), ("update_info",)]


def test_model_mode_stop_video_download(monkeypatch, tmp_path):
    response = MagicMock()
    response.__enter__.return_value.iter_content.return_value = [b"ab", b"cd"]
    monkeypatch.setattr(tmm.requests, "get", MagicMock(return_value=response))
    mode = ModelTestMode()
    monkeypatch.setattr(
        mode, "check_for_termination_requests", MagicMock(side_effect=[False, True])
    )
    assert mode._get_video_from_url("https://example.com/a.mp4") is None
    assert list((tmp_path / "test_model_media").iterdir()) == []  # Partial file removed


@pytest.mark.parametrize("animals", [0, 1])
def test_ai_model_process_video_stop(monkeypatch, tmp_path, animals):
    """Stop must work also when no frame contains animals, i.e. nothing is returned."""

    for folder in ("video_frames", "detection_output"):
        (tmp_path / folder).mkdir()
    model = AiModel.__new__(AiModel)  # Skip models loading
    model.detection_pipeline = MagicMock()
    model.detection_pipeline.filter_animal_detections.side_effect = lambda _: detections(animals)
    frames = [(Image.new("RGB", (4, 4)), i) for i in range(5)]
    monkeypatch.setattr(model, "get_video_frames", lambda path: iter(frames))
    monkeypatch.setattr(AiModel, "blur_non_animal_detections", False)

    stop = MagicMock(side_effect=[False, False, True])
    assert len(list(model.process_video("a.mp4", True, stop))) == 2 * animals
    assert model.detection_pipeline.run_detection.call_count == 2
    # Without the function, all the frames are processed
    assert len(list(model.process_video("a.mp4", True))) == 5 * animals
    assert model.detection_pipeline.run_detection.call_count == 2 + 5


@pytest.fixture
def model_mode(monkeypatch):
    """TestModelMode with mocked model, downloads and results processing."""

    mode, calls = ModelTestMode(), MagicMock()
    mode.ai_model = MagicMock()
    mode.ai_model.process_image.return_value = ("results", "d.jpg")
    mode.ai_model.process_video.return_value = [("r1", "d1.jpg", "f1"), ("r2", "d2.jpg", "f2")]
    calls._get_image_from_url.return_value = "local.jpg"
    calls._get_video_from_url.return_value = "local.mp4"
    calls.image_to_rgb.return_value = "rgb.jpg"
    for name in (
        "_get_image_from_url",
        "_get_video_from_url",
        "image_to_rgb",
        "process_detected_results",
        "process_video_in_tunnel_mode",
    ):
        monkeypatch.setattr(mode, name, getattr(calls, name))
    return SimpleNamespace(mode=mode, calls=calls, emitted=record(mode))


@pytest.mark.parametrize(
    "attributes",
    [{}, {"file_path": "a.mp4", "tunnel_mode": True}],
    ids=["no input", "no tunnel direction"],
)
def test_model_mode_run_missing_input(model_mode, attributes):
    for name, value in attributes.items():
        setattr(model_mode.mode, name, value)
    model_mode.mode.run()
    assert model_mode.emitted == [("run_finished",)]
    assert model_mode.calls.mock_calls == []


def test_model_mode_run_model_failure(model_mode, monkeypatch):
    model_mode.mode.file_path = "a.jpg"
    monkeypatch.setattr(model_mode.mode, "init_model", lambda: False)
    model_mode.mode.run()
    assert model_mode.emitted == [("run_finished",)]
    assert model_mode.calls.mock_calls == []


@pytest.mark.parametrize(
    "attribute, value, local",
    [("url", "http://x/a.jpg", "local.jpg"), ("file_path", "a.jpg", "rgb.jpg")],
)
def test_model_mode_run_image(model_mode, attribute, value, local):
    setattr(model_mode.mode, attribute, value)
    model_mode.mode.run()
    model_mode.mode.ai_model.process_image.assert_called_once_with(local, True)
    model_mode.calls.process_detected_results.assert_called_once_with(local, "results", "d.jpg")
    assert model_mode.mode.last_detection == "d.jpg"
    assert model_mode.emitted == [("run_progress", 10), ("run_finished",)]


@pytest.mark.parametrize(
    "attribute, value, local",
    [("url", "http://x/a.mp4", "local.mp4"), ("file_path", "a.mp4", "a.mp4")],
)
def test_model_mode_run_video(model_mode, attribute, value, local):
    setattr(model_mode.mode, attribute, value)
    model_mode.mode.run()
    model_mode.mode.ai_model.process_video.assert_called_once_with(
        local, True, model_mode.mode.check_for_termination_requests
    )
    assert [call.args for call in model_mode.calls.process_detected_results.call_args_list] == [
        ("f1", "r1", "d1.jpg"),
        ("f2", "r2", "d2.jpg"),
    ]
    assert model_mode.emitted[-1] == ("run_finished",)


@pytest.mark.parametrize(
    "attribute, value, local",
    [("url", "http://x/a.mp4", "local.mp4"), ("file_path", "a.mp4", "a.mp4")],
)
def test_model_mode_run_tunnel_video(model_mode, monkeypatch, attribute, value, local):
    init_model = MagicMock()
    monkeypatch.setattr(model_mode.mode, "init_model", init_model)
    setattr(model_mode.mode, attribute, value)
    model_mode.mode.tunnel_mode = True
    model_mode.mode.tunnel_mode_direction = TrackingRegion.UP
    model_mode.mode.run()
    init_model.assert_not_called()
    model_path, *others = model_mode.calls.process_video_in_tunnel_mode.call_args.args
    assert model_path.name == "MDV6b-yolov9c_openvino_model"
    assert others == [local, TrackingRegion.UP]
    assert model_mode.emitted[-1] == ("run_finished",)


@pytest.mark.parametrize("url", ["http://x/a.jpg", "http://x/a.mp4"])
def test_model_mode_run_download_failure(model_mode, url):
    model_mode.calls._get_image_from_url.return_value = None
    model_mode.calls._get_video_from_url.return_value = None
    model_mode.mode.url = url
    model_mode.mode.run()
    model_mode.calls.process_detected_results.assert_not_called()
    assert model_mode.emitted[-1] == ("run_finished",)


def test_model_mode_run_unexpected_error(model_mode, caplog):
    model_mode.mode.file_path = "a.jpg"
    model_mode.mode.ai_model.process_image.side_effect = ValueError("bad inference")
    model_mode.mode.run()
    assert model_mode.emitted == [
        ("run_progress", 10),
        ("error_occurred", "Run stopped due to an unexpected error: bad inference"),
        ("run_finished",),
    ]
    assert "ValueError: bad inference" in caplog.text


def test_model_mode_run_corrupt_image(tmp_path):
    file = tmp_path / "corrupt.jpg"
    file.write_bytes(b"not an image")
    mode = ModelTestMode()
    mode.ai_model = MagicMock()
    mode.file_path = str(file)
    emitted = record(mode)
    mode.run()
    assert [name for name, *_ in emitted] == ["run_progress", "error_occurred", "run_finished"]
    mode.ai_model.process_image.assert_not_called()


def test_model_mode_run_video_with_empty_frames(doubles):
    """Frames without animals must not end the run before the last one is processed."""

    mode = ModelTestMode()
    mode.ai_model = MagicMock()
    mode.ai_model.process_video.return_value = [
        (None, None, "f1.jpg"),
        (detections(0), "d2.jpg", "f2.jpg"),
        (None, None, "f3.jpg"),
    ]
    mode.file_path = "a.mp4"
    emitted = record(mode)
    mode.run()
    assert emitted == [("run_progress", 10), ("update_image", "d2.jpg"), ("run_finished",)]
    doubles.send.assert_called_once()
