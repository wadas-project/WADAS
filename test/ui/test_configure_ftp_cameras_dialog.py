from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from pyftpdlib.authorizers import AuthenticationFailed
from PySide6.QtWidgets import QCheckBox, QDialogButtonBox, QLineEdit, QRadioButton

from wadas.domain.camera import cameras
from wadas.domain.database import DataBase
from wadas.domain.ftp_camera import FTPCamera
from wadas.domain.ftps_server import FTPsServer
from wadas.ui.configure_ftp_cameras_dialog import DialogFTPCameras


@pytest.fixture
def mock_ftp_server_state(monkeypatch):
    """Mock FTP Server state."""
    # Save original state
    original_server = FTPsServer.ftps_server

    # Reset
    FTPsServer.ftps_server = None

    yield

    # Restore
    FTPsServer.ftps_server = original_server


def test_ftp_cameras_dialog_initial_state(qtbot, mock_ftp_server_state, mock_notifier_state):
    """Test initial state of FTP cameras dialog."""
    dialog = DialogFTPCameras()
    qtbot.addWidget(dialog)

    # Check default values
    assert dialog.ui.lineEdit_ip.text() == "0.0.0.0"
    assert dialog.ui.lineEdit_port.text() == "21"

    # Check buttons
    assert dialog.ui.pushButton_stopFTPServer.isEnabled() is False
    assert dialog.ui.buttonBox.button(QDialogButtonBox.Ok).isEnabled() is False


def test_ftp_cameras_dialog_add_camera(qtbot, mock_ftp_server_state, mock_notifier_state):
    """Test adding an FTP camera row."""
    dialog = DialogFTPCameras()
    qtbot.addWidget(dialog)

    # Initially one row is added by __init__
    # We check for widgets
    assert dialog.findChild(QLineEdit, "lineEdit_camera_id_0") is not None

    # Add another camera
    dialog.ui.pushButton_addFTPCamera.click()

    # Row 1 should exist
    assert dialog.findChild(QLineEdit, "lineEdit_camera_id_1") is not None


def test_ftp_cameras_dialog_validation(qtbot, mock_ftp_server_state, mock_notifier_state):
    """Test validation logic enables OK button."""
    dialog = DialogFTPCameras()
    qtbot.addWidget(dialog)

    # Fill valid server info
    dialog.ui.lineEdit_ip.setText("127.0.0.1")
    dialog.ui.lineEdit_port.setText("2121")
    dialog.ui.lineEdit_passive_port_range_start.setText("60000")
    dialog.ui.lineEdit_passive_port_range_end.setText("60010")
    dialog.ui.lineEdit_max_conn.setText("10")
    dialog.ui.lineEdit_max_conn_ip.setText("5")

    # Mock file existence for SSL key/cert and folder
    with patch("os.path.isfile", return_value=True), patch("os.path.isdir", return_value=True):

        dialog.ui.label_key_file_path.setText("key.pem")
        dialog.ui.label_certificate_file_path.setText("cert.pem")
        dialog.ui.label_FTPServer_path.setText("/tmp/ftp")

        # Fill camera info (row 0)
        id_edit = dialog.findChild(QLineEdit, "lineEdit_camera_id_0")
        # There is no username field in add_ftp_camera, only ID and Password
        # The ID is used as username in test_ftp_server
        pass_edit = dialog.findChild(QLineEdit, "lineEdit_password_0")

        id_edit.setText("FTPCam1")
        pass_edit.setText("pass")

        # Trigger validation
        dialog.validate()

        # Check if OK button is enabled
        assert dialog.ui.buttonBox.button(QDialogButtonBox.Ok).isEnabled() is True


@pytest.fixture
def ftp_setup(mock_ftp_server_state, mock_notifier_state, monkeypatch, tmp_path):
    """Project with two FTP cameras and their credentials, as after loading it from file."""
    passwords = {"cam1": "pass1", "cam2": "pass2"}
    prefix = "WADAS_FTP_camera_"

    def get_credential(service, _):
        camera_id = service.removeprefix(prefix)
        if camera_id in passwords:
            return SimpleNamespace(username=camera_id, password=passwords[camera_id])

    keyring = MagicMock()
    keyring.get_credential.side_effect = get_credential
    keyring.set_password.side_effect = lambda service, user, password: passwords.update(
        {user: password}
    )
    monkeypatch.setattr("wadas.ui.configure_ftp_cameras_dialog.keyring", keyring)
    monkeypatch.setattr(DataBase, "get_enabled_db", lambda: None)

    original_cameras = cameras.copy()
    cameras.clear()
    server = FTPsServer("127.0.0.1", 2121, [60000], 5, 5, "cert.pem", "key.pem", str(tmp_path))
    for camera_id, password in passwords.items():
        folder = tmp_path / camera_id
        folder.mkdir()
        cameras.append(FTPCamera(camera_id, str(folder)))
        server.add_user(camera_id, password, str(folder))
    FTPsServer.ftps_server = server
    yield SimpleNamespace(passwords=passwords, keyring=keyring, folder=tmp_path)
    cameras[:] = original_cameras


def can_login(camera_id, password):
    """Check the credentials in the same way the FTP server does."""
    try:
        FTPsServer.ftps_server.authorizer.validate_authentication(camera_id, password, None)
        return True
    except AuthenticationFailed:
        return False


def test_ok_without_changes_keeps_logins(qtbot, ftp_setup):
    """Test that unmodified cameras can still log in after pressing OK."""
    dialog = DialogFTPCameras()
    qtbot.addWidget(dialog)
    dialog.accept_and_close()

    assert can_login("cam1", "pass1") and can_login("cam2", "pass2")
    assert [camera.id for camera in cameras] == ["cam1", "cam2"]
    ftp_setup.keyring.set_password.assert_not_called()


def test_ok_with_changed_password(qtbot, ftp_setup):
    """Test that a new password replaces the old one, without affecting other cameras."""
    dialog = DialogFTPCameras()
    qtbot.addWidget(dialog)
    dialog.findChild(QLineEdit, "lineEdit_password_0").setText("new")
    dialog.accept_and_close()

    assert can_login("cam1", "new") and not can_login("cam1", "pass1")
    assert can_login("cam2", "pass2")
    assert ftp_setup.passwords == {"cam1": "new", "cam2": "pass2"}


def test_ok_with_missing_credentials(qtbot, ftp_setup):
    """Test that the password typed for a camera without stored credentials is saved."""
    del ftp_setup.passwords["cam2"]
    dialog = DialogFTPCameras()
    qtbot.addWidget(dialog)
    password = dialog.findChild(QLineEdit, "lineEdit_password_1")
    assert password.text() == ""
    password.setText("typed")
    dialog.accept_and_close()

    assert ftp_setup.passwords == {"cam1": "pass1", "cam2": "typed"}
    assert can_login("cam1", "pass1") and can_login("cam2", "typed")


def test_ok_with_changed_folder(qtbot, ftp_setup):
    """Test that cameras are moved to the new FTP server folder."""
    new_folder = ftp_setup.folder / "new"
    new_folder.mkdir()
    dialog = DialogFTPCameras()
    qtbot.addWidget(dialog)
    dialog.ui.label_FTPServer_path.setText(str(new_folder))
    dialog.accept_and_close()

    for camera in cameras:
        expected = new_folder / camera.id
        assert camera.ftp_folder == str(expected)
        assert expected.is_dir()
        assert FTPsServer.ftps_server.authorizer.get_home_dir(camera.id) == str(expected)
        assert can_login(camera.id, ftp_setup.passwords[camera.id])


def test_ok_with_added_and_removed_cameras(qtbot, ftp_setup):
    """Test that only the cameras listed in the dialog can log in."""
    dialog = DialogFTPCameras()
    qtbot.addWidget(dialog)
    dialog.ui.pushButton_addFTPCamera.click()
    dialog.findChild(QLineEdit, "lineEdit_camera_id_2").setText("cam3")
    dialog.findChild(QLineEdit, "lineEdit_password_2").setText("pass3")
    dialog.findChild(QCheckBox, "checkBox_enable_2").setChecked(True)
    dialog.findChild(QRadioButton, "radioButton_camera_0").setChecked(True)
    dialog.remove_ftp_camera()
    dialog.accept_and_close()

    assert [camera.id for camera in cameras] == ["cam2", "cam3"]
    assert can_login("cam2", "pass2") and can_login("cam3", "pass3")
    assert not can_login("cam1", "pass1")


def test_ok_with_adjacent_cameras_renamed(qtbot, ftp_setup):
    """Test that no old ID is left when renaming cameras next to each other."""
    dialog = DialogFTPCameras()
    qtbot.addWidget(dialog)
    dialog.findChild(QLineEdit, "lineEdit_camera_id_0").setText("new1")
    dialog.findChild(QLineEdit, "lineEdit_camera_id_1").setText("new2")
    dialog.accept_and_close()

    assert [camera.id for camera in cameras] == ["new1", "new2"]
    assert can_login("new1", "pass1") and can_login("new2", "pass2")
    assert not can_login("cam1", "pass1") and not can_login("cam2", "pass2")
