"""Tests checking the results of the detection pipeline according to the number of images."""

import numpy as np
import pytest
from PIL import Image
from supervision import Detections

from wadas.ai.pipeline import DetectionPipeline, txt_animalclasses
from wadas.domain.ai_model import AiModel

IMAGE = Image.new("RGB", (100, 100))
VERSION = next(iter(txt_animalclasses))
LABELS = txt_animalclasses[VERSION]["en"]


@pytest.fixture
def pipeline(monkeypatch):
    """Pipeline whose models find an animal of the first class in each image."""

    pipeline = DetectionPipeline.__new__(DetectionPipeline)  # Skip models loading
    pipeline.animal_class_idx = 0
    pipeline.language = "en"

    class Detector:
        def run(self, images, detection_threshold):
            return [
                {
                    "img_id": "img",
                    "detections": Detections(
                        xyxy=np.array([[10, 10, 90, 90]], dtype=np.float32),
                        confidence=np.array([0.9], dtype=np.float32),
                        class_id=np.array([0]),
                    ),
                    "labels": ["animal 0.90"],
                }
                for _ in images
            ]

    class Classifier:
        version = VERSION

        def predictOnImages(self, request):
            logits = np.zeros((1, len(LABELS)), dtype=np.float32)
            logits[0, 0] = 0.9
            return [logits for _ in request]

    pipeline.detection_model = Detector()
    pipeline.classifier = Classifier()
    monkeypatch.setattr(
        pipeline, "run_model", lambda model, *args, **kwargs: model(*args, **kwargs)
    )
    return pipeline


def test_single_image(pipeline):
    results = pipeline.run_detection(IMAGE, 0.5)
    assert results["labels"] == ["animal 0.90"]
    animals = pipeline.classify(IMAGE, results, 0.5)
    assert [animal["classification"][0] for animal in animals] == [LABELS[0]]


@pytest.mark.parametrize("container", [list, tuple])
@pytest.mark.parametrize("count", [1, 2])
def test_list_of_images(pipeline, container, count):
    images = container([IMAGE] * count)
    results = pipeline.run_detection(images, 0.5)
    assert isinstance(results, list) and len(results) == count
    classified = pipeline.classify(images, results, 0.5)
    assert len(classified) == count
    assert all(animals[0]["classification"][0] == LABELS[0] for animals in classified)


@pytest.mark.parametrize("classification", [True, False])
@pytest.mark.parametrize("frames", [1, 2])
def test_short_video(pipeline, monkeypatch, frames, classification):
    model = AiModel.__new__(AiModel)
    model.detection_pipeline = pipeline
    monkeypatch.setattr(AiModel, "classification_threshold", 0.5)
    monkeypatch.setattr(model, "get_video_frames", lambda path: ((IMAGE, i) for i in range(frames)))
    saved = []
    monkeypatch.setattr(model, "save_preview_video", lambda images, path: saved.extend(images))
    tracked, video_path, _, count = model.process_video_offline(
        "a.mp4", classification=classification, save_processed_video=True
    )
    assert len(saved) == frames
    assert video_path.endswith("_classified.mp4" if classification else "_detected.mp4")
    assert len(tracked) == (frames if classification else 0)
    assert count == 1
