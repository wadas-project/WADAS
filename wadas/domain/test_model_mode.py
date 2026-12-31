# This file is part of WADAS project.
#
# WADAS is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# WADAS is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE. See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with WADAS. If not, see <https://www.gnu.org/licenses/>.
#
# Author(s): Stefano Dell'Osa, Alessandro Palla, Cesare Di Mauro, Antonio Farina
# Date: 2024-08-16
# Description: Module containing Test Model mode class and methods.

import logging
import os
import re
from pathlib import Path

import requests
from PIL import Image

from wadas.ai.object_counter import ObjectCounter
from wadas.domain.detection_event import DetectionEvent
from wadas.domain.operation_mode import OperationMode
from wadas.domain.utils import get_timestamp

logger = logging.getLogger(__name__)
module_dir_path = Path(__file__).parent


class TestModelMode(OperationMode):
    def __init__(self):
        super(TestModelMode, self).__init__()
        self.modename = "test_model_mode"
        self.url = ""
        self.file_path = ""
        self.tunnel_mode = False
        self.tunnel_mode_direction = None
        self.last_classified_animals_str = ""
        self.type = OperationMode.OperationModeTypes.TestModelMode

    def is_video(self, str):
        video_formats = r"\.(mp4|avi|mov|mkv|wmv)$"

        return bool(re.search(video_formats, str, re.IGNORECASE))

    def _get_image_from_url(self, url):
        """Method to get image from url"""

        logger.info("Processing image from URL: %s", url)

        try:
            response = requests.get(url, stream=True, timeout=10)
            response.raise_for_status()  # Generate exception for HTTP errors (es. 404, 500)

            return self.image_to_rgb(response.raw)

        except requests.exceptions.ConnectionError:
            logger.error("Failed to connect to URL: %s", url)
        except requests.exceptions.Timeout:
            logger.error("Request timed out for URL: %s", url)
        except requests.exceptions.HTTPError as err:
            logger.error("HTTP error %s for URL: %s", err.response.status_code, url)
        except requests.exceptions.RequestException:
            logger.exception("Error downloading image from URL: %s", url)

        return None

    def _get_video_from_url(self, url):
        """Method to get video from URL and save it to disk"""

        logger.info("Processing video from url: %s", url)

        os.makedirs("test_model_media", exist_ok=True)

        # Extract file extension
        file_extension = os.path.splitext(url.split("?")[0])[1]

        video_path = os.path.join(
            "test_model_media", f"video_test_model_{get_timestamp()}{file_extension}"
        )

        stopped = False
        try:
            # Download video in streaming mode
            with requests.get(url, stream=True, allow_redirects=True, timeout=10) as response:
                response.raise_for_status()  # Raise exception for HTTP errors

                # Write video to file
                with open(video_path, "wb") as video_file:
                    for chunk in response.iter_content(chunk_size=8192):
                        if stopped := self.check_for_termination_requests():
                            break
                        video_file.write(chunk)

            if stopped:
                self.delete_media(video_path)  # Partial download
                return None

            logger.info("Saved video at: %s", video_path)
            return video_path

        except requests.exceptions.RequestException:
            logger.exception("Failed to download video:")
            return None

    def image_to_rgb(self, image):
        """Method to convert image to RGB format"""

        converted_img = Image.open(image).convert("RGB")

        # Save image to disk
        os.makedirs("test_model_media", exist_ok=True)
        img_path = os.path.join(
            "test_model_media", "image_test_model_" + str(get_timestamp()) + ".jpg"
        )
        converted_img.save(img_path)
        logger.info("Saved processed image at: %s", img_path)

        return img_path

    def process_detected_results(self, img_path, det_results, detected_img_path):
        """Method to process results of detection"""

        # Check if detection has returned results
        if not detected_img_path or not det_results:
            logger.info("No animal detected.")
            return

        # Since we don't have cameras in Test Model Mode,
        # we create dummy detection event with VirtualTestCamera
        detection_event = DetectionEvent(
            "VirtualTestCamera", get_timestamp(), img_path, detected_img_path, det_results, True
        )
        # Trigger image update in WADAS mainwindow
        self.update_image.emit(detection_event.detection_media_path)
        message = "WADAS has detected an animal!"
        if self.check_for_termination_requests():
            return

        # Classify if detection has identified animals
        if len(detection_event.detected_animals["detections"].xyxy):
            logger.info("Running classification on detection result(s)...")

            self._classify(detection_event)
            if detection_event.classification_media_path:
                # Trigger image update in WADAS mainwindow
                self.update_image.emit(detection_event.classification_media_path)
                self.update_info.emit()
                message = (
                    f"WADAS has classified '{self.last_classified_animals_str}' "
                    f"animal from camera {detection_event.classification_media_path}!"
                )
            else:
                logger.info("No animal classified.")
                message = ""

        # Send notification
        self.send_notification(detection_event, message)

    def process_video_in_tunnel_mode(self, model_path, video_path, tunnel_entrance_direction):
        """ "Method containing logic to trigger tunnel mode video processing"""

        obj_counter = ObjectCounter(
            show=False,
            region=tunnel_entrance_direction,
            model=model_path,
            classes=[0],
        )
        for detected_img_path in obj_counter.process_video_demo(video_path, True):
            if self.check_for_termination_requests():
                return
            self.update_image.emit(detected_img_path)
            self.update_info.emit()

    def run(self):
        """WADAS test model operation mode.
        Regardless of how the run ends, run_finished is emitted."""

        try:
            self._process_input()
        except Exception as e:
            logger.exception("Unexpected error, stopping the run.")
            self.error_occurred.emit(f"Run stopped due to an unexpected error: {e}")
        finally:
            self.execution_completed()

    def _process_input(self):
        """Method to process the image or video provided by the user."""

        if not self.url and not self.file_path:
            logger.error("Missing required input. Aborting test model mode.")
            return

        if self.tunnel_mode and not self.tunnel_mode_direction:
            logger.error(
                "Unable to proceed with video processing without tunnel entrance direction."
            )
            return

        # Initialize ai model
        # NOTE: tunnel mode has his own model initialization
        if not self.tunnel_mode:
            if not self.init_model():
                return

        if self.check_for_termination_requests():
            return
        self.run_progress.emit(10)

        # Run detection model
        if url := self.url:
            if self.is_video(url):
                if video_path := self._get_video_from_url(url):
                    if self.tunnel_mode:
                        # Tunnel mode processing
                        self.process_video_in_tunnel_mode(
                            (
                                module_dir_path.parent.parent
                                / "model"
                                / "detection"
                                / "MDV6b-yolov9c_openvino_model"
                            ).resolve(),
                            video_path,
                            self.tunnel_mode_direction,
                        )
                    else:
                        # Standard Detection from video processing
                        for (
                            det_results,
                            detected_img_path,
                            video_frame_path,
                        ) in self.ai_model.process_video(
                            video_path, True, self.check_for_termination_requests
                        ):
                            self.process_detected_results(
                                video_frame_path, det_results, detected_img_path
                            )
                else:
                    logger.error("No video file provided. Aborting.")
            else:
                # Image-based detection
                if img_path := self._get_image_from_url(url):
                    det_results, detected_img_path = self.ai_model.process_image(img_path, True)
                    self.last_detection = detected_img_path
                    self.process_detected_results(img_path, det_results, detected_img_path)
                else:
                    logger.error("No image file provided. Aborting.")
        else:
            if self.is_video(self.file_path):
                if self.tunnel_mode:
                    # Process video for tunnel mode
                    self.process_video_in_tunnel_mode(
                        Path(
                            module_dir_path,
                            "..",
                            "..",
                            "model",
                            "detection",
                            "MDV6b-yolov9c_openvino_model",
                        ).resolve(),
                        self.file_path,
                        self.tunnel_mode_direction,
                    )
                else:
                    # Standard Detection processing from video
                    for (
                        det_results,
                        detected_img_path,
                        video_frame_path,
                    ) in self.ai_model.process_video(
                        self.file_path, True, self.check_for_termination_requests
                    ):
                        self.process_detected_results(
                            video_frame_path, det_results, detected_img_path
                        )
            else:
                # Image-based detection
                img_path = self.image_to_rgb(self.file_path)
                det_results, detected_img_path = self.ai_model.process_image(img_path, True)
                self.last_detection = detected_img_path
                self.process_detected_results(img_path, det_results, detected_img_path)
