from unittest.mock import MagicMock

import pytest
from PySide6.QtWidgets import QDialogButtonBox

from wadas.domain.ai_model import AiModel
from wadas.ui.configure_ai_model_dialog import ConfigureAiModel
from wadas.ui.error_message_dialog import WADASErrorMessage


@pytest.fixture
def mock_ai_model_state(monkeypatch):
    """Mock AiModel state."""
    # Mock class attributes
    monkeypatch.setattr(AiModel, "classification_threshold", 0.5)
    monkeypatch.setattr(AiModel, "detection_threshold", 0.5)
    monkeypatch.setattr(AiModel, "video_fps", 1)
    monkeypatch.setattr(AiModel, "tunnel_mode_detection_threshold", 0.5)
    monkeypatch.setattr(AiModel, "language", "en")
    monkeypatch.setattr(AiModel, "detection_device", "auto")
    monkeypatch.setattr(AiModel, "classification_device", "auto")
    monkeypatch.setattr(AiModel, "classification_model_version", "DFv1.2")

    # Mock txt_animalclasses
    mock_classes = {"DFv1.2": ["en", "it"]}
    monkeypatch.setattr("wadas.ui.configure_ai_model_dialog.txt_animalclasses", mock_classes)

    # Mock openvino
    mock_ov = MagicMock()
    mock_ov.Core.return_value.get_available_devices.return_value = ["CPU", "GPU"]
    monkeypatch.setattr("wadas.ui.configure_ai_model_dialog.ov", mock_ov)


def test_ai_model_dialog_initial_state(qtbot, mock_ai_model_state, mock_notifier_state):
    """Test initial state of AI model dialog."""
    dialog = ConfigureAiModel()
    qtbot.addWidget(dialog)

    # Check default values
    assert dialog.ui.lineEdit_classificationThreshold.text() == "0.5"
    assert dialog.ui.lineEdit_detectionThreshold.text() == "0.5"
    assert dialog.ui.lineEdit_video_fps.text() == "1"

    # Check dropdowns
    assert dialog.ui.comboBox_class_lang.currentText() == "en"
    assert dialog.ui.comboBox_detection_dev.currentText() == "auto"

    # OK button should be enabled if data is valid (default data is valid)
    assert dialog.ui.buttonBox.button(QDialogButtonBox.Ok).isEnabled() is True


def test_ai_model_dialog_validation(qtbot, mock_ai_model_state, mock_notifier_state):
    """Test validation logic."""
    dialog = ConfigureAiModel()
    qtbot.addWidget(dialog)

    # Invalid threshold
    dialog.ui.lineEdit_classificationThreshold.setText("1.5")
    assert dialog.ui.buttonBox.button(QDialogButtonBox.Ok).isEnabled() is False

    # Valid threshold
    dialog.ui.lineEdit_classificationThreshold.setText("0.8")
    assert dialog.ui.buttonBox.button(QDialogButtonBox.Ok).isEnabled() is True

    # Invalid FPS
    dialog.ui.lineEdit_video_fps.setText("-1")
    assert dialog.ui.buttonBox.button(QDialogButtonBox.Ok).isEnabled() is False


def test_ai_model_dialog_save(qtbot, mock_ai_model_state, mock_notifier_state):
    """Test saving configuration."""
    dialog = ConfigureAiModel()
    qtbot.addWidget(dialog)

    # Change values
    dialog.ui.lineEdit_classificationThreshold.setText("0.7")
    dialog.ui.comboBox_class_lang.setCurrentText("it")

    # Accept
    dialog.accept_and_close()

    # Verify AiModel updated
    assert AiModel.classification_threshold == 0.7
    assert AiModel.language == "it"


@pytest.mark.parametrize("broken", [None, "detection", "classification"])
def test_ai_model_dialog_unreadable_model_config(
    qtbot, mock_ai_model_state, mock_notifier_state, monkeypatch, tmp_path, broken
):
    """Test that the user is informed when the configuration of a model cannot be read."""
    for model_type, attribute in (
        ("detection", "det_models_dir_path"),
        ("classification", "class_models_dir_path"),
    ):
        model_dir = tmp_path / model_type / "model"
        model_dir.mkdir(parents=True)
        (model_dir / f"{model_type}_model.bin").touch()
        config = "tunnel_mode: [" if model_type == broken else "tunnel_mode: true"
        (model_dir / "config.yaml").write_text(config)
        monkeypatch.setattr(
            f"wadas.ui.configure_ai_model_dialog.{attribute}", tmp_path / model_type
        )
    shown = []
    monkeypatch.setattr(WADASErrorMessage, "exec", lambda self: shown.append(self.text()))

    dialog = ConfigureAiModel()
    qtbot.addWidget(dialog)

    if broken:
        assert len(shown) == 1
        assert f"{broken}_model" in shown[0]
    else:
        assert shown == []
    # Models are listed even if their configuration cannot be read
    assert dialog.ui.comboBox_detection_model_version.findText("detection_model") >= 0
    assert dialog.ui.comboBox_classification_model_version.findText("classification_model") >= 0


@pytest.mark.parametrize(
    "detection, classification, expected_detection, expected_classification",
    [
        ("CPU", "GPU", "CPU", "GPU"),
        ("GPU", "NPU", "GPU", "auto"),
        ("NPU", "GPU", "auto", "GPU"),
        ("NPU", "NPU", "auto", "auto"),
    ],
)
def test_ai_model_dialog_unavailable_devices(
    qtbot,
    mock_ai_model_state,
    mock_notifier_state,
    monkeypatch,
    detection,
    classification,
    expected_detection,
    expected_classification,
):
    """Test that only the devices not available on the system (NPU) are replaced with auto."""
    monkeypatch.setattr(AiModel, "detection_device", detection)
    monkeypatch.setattr(AiModel, "classification_device", classification)
    dialog = ConfigureAiModel()
    qtbot.addWidget(dialog)
    assert dialog.ui.comboBox_detection_dev.currentText() == expected_detection
    assert dialog.ui.comboBox_class_dev.currentText() == expected_classification

    dialog.accept_and_close()
    assert AiModel.detection_device == expected_detection
    assert AiModel.classification_device == expected_classification
