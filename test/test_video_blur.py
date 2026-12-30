"""Tests checking that non-animal detections are blurred in processed videos.

AI models are replaced by fixed results, while filtering, drawing and blurring are the actual ones.
"""

import numpy as np
import pytest
from PIL import Image
from supervision import Detections

from wadas.ai.pipeline import DetectionPipeline
from wadas.domain.ai_model import AiModel

ANIMAL, PERSON = 0, 1
ANIMAL_BOX, PERSON_BOX = [10, 10, 90, 90], [110, 10, 190, 90]


def make_results(*class_ids):
    boxes = {ANIMAL: ANIMAL_BOX, PERSON: PERSON_BOX}
    names = {ANIMAL: "animal", PERSON: "person"}
    return {
        "img_id": "img",
        "detections": Detections(
            xyxy=np.array([boxes[i] for i in class_ids], dtype=np.float32).reshape(-1, 4),
            confidence=np.full(len(class_ids), 0.9, dtype=np.float32),
            class_id=np.array(class_ids, dtype=int),
        ),
        "labels": [f"{names[i]} 0.90" for i in class_ids],
    }


@pytest.fixture
def pipeline():
    pipeline = DetectionPipeline.__new__(DetectionPipeline)  # Skip models loading
    pipeline.animal_class_idx = ANIMAL
    return pipeline


@pytest.mark.parametrize(
    "class_ids, animals",
    [((ANIMAL, PERSON), 1), ((PERSON, ANIMAL, ANIMAL), 2), ((PERSON,), 0), ((), 0)],
)
def test_filter_animal_detections(pipeline, class_ids, animals):
    results = make_results(*class_ids)
    filtered = pipeline.filter_animal_detections(results)
    assert filtered["detections"].class_id.tolist() == [ANIMAL] * animals
    assert filtered["detections"].xyxy.tolist() == [ANIMAL_BOX] * animals
    assert len(filtered["detections"].confidence) == animals
    assert filtered["labels"] == ["animal 0.90"] * animals
    assert filtered["img_id"] == "img"
    # Original results are not modified
    assert results["detections"].class_id.tolist() == list(class_ids)
    assert len(results["detections"].xyxy) == len(results["labels"]) == len(class_ids)


def inner(frame, box):
    """Content of a box, without the borders where the detection square is drawn."""

    x1, y1, x2, y2 = box
    return np.array(frame)[y1 + 30 : y2 - 10, x1 + 10 : x2 - 10].astype(float)


@pytest.mark.parametrize("blur", [True, False])
@pytest.mark.parametrize("classification", [True, False])
def test_people_are_blurred_in_videos(pipeline, monkeypatch, classification, blur):
    noise = np.random.default_rng(0).integers(0, 256, (100, 200, 3), dtype=np.uint8)
    original = Image.fromarray(noise)
    # Animal and person, person only, animal only
    results = [make_results(ANIMAL, PERSON), make_results(PERSON), make_results(ANIMAL)]

    def animal():
        return {
            "id": 0,
            "classification": ["bear", np.float32(0.9)],
            "xyxy": ANIMAL_BOX,
            "class_probs": {"bear": 0.9},
        }

    model = AiModel.__new__(AiModel)
    model.detection_pipeline = pipeline
    pipeline.detection_model = type("Model", (), {"run": None})
    monkeypatch.setattr(pipeline, "run_model", lambda *args, **kwargs: results)
    monkeypatch.setattr(pipeline, "classify", lambda *args: [[animal()], [], [animal()]])
    frames = [(original.copy(), i) for i in range(len(results))]
    monkeypatch.setattr(model, "get_video_frames", lambda path: iter(frames))
    monkeypatch.setattr(AiModel, "blur_non_animal_detections", blur)
    saved, snapshots = [], []
    monkeypatch.setattr(model, "save_preview_video", lambda images, path: saved.extend(images))
    monkeypatch.setattr(
        model,
        "_save_detection_snapshot",
        lambda video_path, frame, classification: snapshots.append(frame) or "snapshot.jpg",
    )

    model.process_video_offline(
        "a.mp4", classification=classification, save_processed_video=True, save_snapshot=True
    )

    assert len(saved) == 3
    assert len(snapshots) == 1
    for frame, has_person in zip((*saved, *snapshots), (True, True, False, True)):
        person = inner(frame, PERSON_BOX)
        if blur and has_person:
            assert person.std() < inner(original, PERSON_BOX).std() / 4
        else:
            np.testing.assert_array_equal(person, inner(original, PERSON_BOX))
        # The animal is never blurred
        np.testing.assert_array_equal(inner(frame, ANIMAL_BOX), inner(original, ANIMAL_BOX))
