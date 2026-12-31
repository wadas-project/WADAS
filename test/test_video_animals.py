"""Tests checking how videos are handled in Animal Detection Mode according to the animals found.

AI models are replaced by fixed results, while the processing of the video is the actual one.
"""

from unittest.mock import MagicMock

import numpy as np
import pytest
from PIL import Image
from supervision import Detections

from wadas.ai.pipeline import DetectionPipeline
from wadas.domain.ai_model import AiModel
from wadas.domain.animal_detection_mode import AnimalDetectionAndClassificationMode
from wadas.domain.custom_classification_mode import CustomClassificationMode
from wadas.domain.database import DataBase

ANIMAL, PERSON = 0, 1


def make_results(animals, people=0):
    count = animals + people
    return {
        "img_id": "img",
        "detections": Detections(
            xyxy=np.array([[60, 60, 90, 90]] * count, dtype=np.float32).reshape(-1, 4),
            confidence=np.full(count, 0.9, dtype=np.float32),
            class_id=np.array([ANIMAL] * animals + [PERSON] * people, dtype=int),
        ),
        "labels": ["animal 0.90"] * animals + ["person 0.90"] * people,
    }


@pytest.fixture
def detect(monkeypatch):
    """Provide a function processing a video with the given results, one for each frame."""

    def _detect(results):
        pipeline = DetectionPipeline.__new__(DetectionPipeline)  # Skip models loading
        pipeline.animal_class_idx = ANIMAL
        pipeline.detection_model = MagicMock()
        monkeypatch.setattr(pipeline, "run_model", lambda *args, **kwargs: results)
        model = AiModel.__new__(AiModel)
        model.detection_pipeline = pipeline
        # The color of each frame is its index
        frames = [(Image.new("RGB", (100, 100), (i, i, i)), i) for i in range(len(results))]
        monkeypatch.setattr(model, "get_video_frames", lambda path: iter(frames))
        model.saved, model.snapshots = [], []
        monkeypatch.setattr(
            model, "save_preview_video", lambda images, path: model.saved.extend(images)
        )
        monkeypatch.setattr(
            model,
            "_save_detection_snapshot",
            lambda video_path, frame, classification: model.snapshots.append(
                frame.getpixel((0, 0))[0]
            )
            or "snapshot.jpg",
        )
        return model

    return _detect


@pytest.mark.parametrize(
    "results",
    [[make_results(0)] * 3, [make_results(0, people=1)] * 2, [make_results(0)], []],
    ids=["empty", "people only", "single frame", "no frames"],
)
def test_video_without_animals(detect, results):
    model = detect(results)
    result = model.process_video_offline("a.mp4", False, True, True)
    assert result == ([], "", "", 0)
    assert model.saved == model.snapshots == []


@pytest.mark.parametrize(
    "animals, count, snapshot_frame",
    [((1, 2, 1), 2, 0), ((0, 0, 1), 1, 2), ((0, 1, 3, 0), 3, 1)],
)
def test_video_with_animals(detect, animals, count, snapshot_frame):
    model = detect([make_results(number, people=1) for number in animals])
    tracked, video_path, snapshot, animals_count = model.process_video_offline(
        "a.mp4", False, True, True
    )
    assert tracked == []
    assert video_path.endswith("a_detected.mp4")
    assert snapshot == "snapshot.jpg"
    assert animals_count == count
    assert model.snapshots == [snapshot_frame]
    assert len(model.saved) == len(animals)  # Frames without animals are kept in the video


@pytest.mark.parametrize("animals, alerts", [((0, 0), 0), ((0, 2), 1)])
def test_alerts_only_with_animals(qapp, detect, monkeypatch, animals, alerts):
    """Test that event, notification and actuation depend on the presence of animals."""
    db = MagicMock()
    monkeypatch.setattr(DataBase, "get_enabled_db", lambda: db)
    mode = AnimalDetectionAndClassificationMode(classification=False)
    mode.ai_model = detect([make_results(number) for number in animals])
    mode.is_notifier_enabled = True
    for name in ("send_notification", "actuate", "check_for_termination_requests"):
        monkeypatch.setattr(mode, name, MagicMock())

    mode._process_media({"media_path": "a.mp4", "camera_id": "cam"})

    assert db.insert_into_db.call_count == alerts
    assert mode.send_notification.call_count == alerts
    assert mode.actuate.call_count == alerts
    if alerts:
        assert db.insert_into_db.call_args[0][0].detected_animals["count"] == max(animals)


@pytest.mark.parametrize(
    "fps, empty_frames, count", [(1, 3, 1), (1, 12, 2), (5, 12, 1), (5, 50, 1), (5, 52, 2)]
)
def test_classified_animal_coming_back(detect, monkeypatch, fps, empty_frames, count):
    """Test that an animal seen again is a new one only after 10 seconds, whatever the fps."""
    monkeypatch.setattr(AiModel, "video_fps", fps)
    animals = [1] + [0] * empty_frames + [1]
    model = detect([make_results(number) for number in animals])
    classified = [
        [
            {
                "id": 0,
                "classification": ["bear", np.float32(0.9)],
                "class_probs": {"bear": 0.9},
                "xyxy": [60, 60, 90, 90],
            }
        ]
        * number
        for number in animals
    ]
    monkeypatch.setattr(model.detection_pipeline, "classify", lambda *args: classified)
    tracked, _, _, animals_count = model.process_video_offline("a.mp4", True, True, True)
    assert animals_count == count
    assert len(tracked) == 2  # Frames without animals do not affect the results
    assert len(model.saved) == len(animals)


@pytest.mark.parametrize(
    "target, snapshots", [("wolf", [3]), ("bear", [1]), ("chamois", [])], ids=str
)
def test_only_target_species_notified(qapp, detect, monkeypatch, target, snapshots):
    """Test that snapshot, notification and actuation are only done for target species.
    The snapshot is the first frame with any of them."""
    monkeypatch.setattr(DataBase, "get_enabled_db", lambda: None)
    frames = [[], ["bear"], ["bear"], ["bear", "wolf"], ["wolf"], ["bear"]]
    model = detect([make_results(len(species)) for species in frames])
    classified = [
        [
            {
                "id": i,
                "classification": [name, np.float32(0.9)],
                "class_probs": {n: 0.9 if n == name else 0.1 for n in ("bear", "wolf")},
                "xyxy": [60, 60, 90, 90] if name == "bear" else [10, 60, 40, 90],
            }
            for i, name in enumerate(species)
        ]
        for species in frames
    ]
    monkeypatch.setattr(model.detection_pipeline, "classify", lambda *args: classified)
    mode = CustomClassificationMode([target])
    mode.ai_model = model
    mode.is_notifier_enabled = True
    for name in ("send_notification", "actuate", "check_for_termination_requests"):
        monkeypatch.setattr(mode, name, MagicMock())

    mode._process_media({"media_path": "a.mp4", "camera_id": "cam"})

    assert model.snapshots == snapshots
    assert mode.send_notification.call_count == mode.actuate.call_count == len(snapshots)
    if snapshots:
        assert mode.send_notification.call_args[0][0].preview_image == "snapshot.jpg"
