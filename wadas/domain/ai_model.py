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
# Date: 2024-08-14
# Description: Module containing AI Model based logic (detection & classification).

import logging
import os
from collections import defaultdict
from pathlib import Path

import cv2
import numpy as np
import supervision as sv
from PIL import Image, ImageFile, UnidentifiedImageError
from PytorchWildlife import utils as pw_utils

from wadas.ai import DetectionPipeline
from wadas.ai.object_tracker import ObjectTracker
from wadas.domain.video_writer import create_browser_compatible_video_writer

logger = logging.getLogger(__name__)
ImageFile.LOAD_TRUNCATED_IMAGES = True
module_dir_path = Path(__file__).resolve().parent


class AiModel:
    """Class containing AI Model functionalities (detection & classification)"""

    detection_device = "auto"
    classification_device = "auto"
    classification_threshold = 0.5
    detection_threshold = 0.5
    language = "en"
    video_fps = 1
    max_missed_seconds = 10  # Animals missing for longer are considered as new ones
    distributed_inference = False
    detection_model_version = "MDV5-yolov5"
    classification_model_version = "DFv1.2"
    tunnel_mode_detection_device = "cpu"
    tunnel_mode_detection_threshold = 0.5
    tunnel_mode_detection_model_version = "MDV6b-yolov9c"
    blur_non_animal_detections = True

    def __init__(self):
        # Initializing the MegaDetectorV5 model for image detection
        logger.info(
            "Initializing %s AI detection model for image detection on '%s' device and"
            " %s model for classification on '%s' device...",
            AiModel.detection_model_version,
            AiModel.detection_device,
            AiModel.classification_model_version,
            AiModel.classification_device,
        )
        logger.info(
            "Blur of non-animals detection is %s.",
            "enabled" if AiModel.blur_non_animal_detections else "disabled",
        )
        self.detection_pipeline = DetectionPipeline(
            detection_device=AiModel.detection_device,
            classification_device=AiModel.classification_device,
            language=AiModel.language,
            distributed_inference=AiModel.distributed_inference,
            megadetector_version=AiModel.detection_model_version,
            deepfaune_version=AiModel.classification_model_version,
        )

        self.original_image = ""

        # Create required output folders
        os.makedirs("detection_output", exist_ok=True)
        os.makedirs("classification_output", exist_ok=True)
        os.makedirs("wadas_motion_detection", exist_ok=True)
        os.makedirs("video_frames", exist_ok=True)

        logger.debug(
            "Detection threshold: %s, Classification threshold: %s.",
            self.detection_threshold,
            self.classification_threshold,
        )

    @staticmethod
    def check_model(detection_model, classification_model):
        """Method to check if model is initialized."""
        return DetectionPipeline.check_models(detection_model, classification_model)

    @staticmethod
    def download_models():
        """Method to check if model is initialized."""
        return DetectionPipeline.download_models()

    @staticmethod
    def blur_bounding_box(img, bbox, kernel_size=51):
        """Method to blur a specific bounding box region in an image.

        Args:
            img: PIL Image or numpy array
            bbox: Bounding box coordinates [x1, y1, x2, y2]
            kernel_size: Size of the Gaussian blur kernel (must be odd)

        Returns:
            PIL Image or numpy array with the blurred region
        """
        # Convert PIL Image to numpy array if necessary
        is_pil = isinstance(img, Image.Image)
        if is_pil:
            img_array = np.array(img)
        else:
            img_array = img

        # Extract bounding box coordinates
        x1, y1, x2, y2 = map(int, bbox)

        # Ensure coordinates are within image bounds
        x1 = max(0, x1)
        y1 = max(0, y1)
        x2 = min(img_array.shape[1], x2)
        y2 = min(img_array.shape[0], y2)

        # Ensure kernel size is odd
        if kernel_size % 2 == 0:
            kernel_size += 1

        # Extract the region to blur
        region = img_array[y1:y2, x1:x2]

        # Apply Gaussian blur to the region
        blurred_region = cv2.GaussianBlur(region, (kernel_size, kernel_size), 0)

        # Replace the original region with the blurred one
        img_array[y1:y2, x1:x2] = blurred_region

        # Convert back to PIL Image if input was PIL Image
        if is_pil:
            return Image.fromarray(img_array)
        return img_array

    def blur_image_bounding_boxes(self, img, results, img_path=None):
        # If blur_non_animal_detections is enabled and there are non-animal detections, blur them

        if not img:
            logger.warning("Invalid image while trying to blur. Skipping frame.")
            return
        if not results:
            logger.warning("Invalid results while trying to blur. Skipping frame.")
            return

        blurred_img = img.copy()
        if len(results["detections"].xyxy) > 0:
            # Get all detections that are not animals (class_id != 1)
            non_animal_mask = (
                results["detections"].class_id != self.detection_pipeline.animal_class_idx
            )
            animal_mask = results["detections"].class_id == self.detection_pipeline.animal_class_idx
            if np.any(non_animal_mask):
                # Get bounding boxes for non-animal detections
                non_animal_boxes = results["detections"].xyxy[non_animal_mask]

                # Blur each non-animal detection
                for bbox in non_animal_boxes:
                    blurred_img = self.blur_bounding_box(blurred_img, bbox)

            # Add the animal bounding boxes back to results to avoid blurring overlapping areas
            if any(animal_mask):
                animal_boxes = results["detections"].xyxy[animal_mask]
                for bbox in animal_boxes:
                    # Extract the original animal region from the unblurred image
                    x1, y1, x2, y2 = map(int, bbox)
                    x1 = max(0, x1)
                    y1 = max(0, y1)
                    x2 = min(img.width, x2)
                    y2 = min(img.height, y2)

                    # Get the original animal region and paste it back onto the blurred image
                    original_region = img.crop((x1, y1, x2, y2))
                    blurred_img.paste(original_region, (x1, y1))

            if img_path:
                blurred_img.save(img_path)
                logger.info("Blurred non-animal detections in image %s.", img_path)
        return blurred_img

    def process_image(self, img_path, save_detection_image: bool):
        """Method to run detection model on provided image."""

        logger.debug("Selected detection device: %s", AiModel.detection_device)

        try:
            img = Image.open(img_path)
            img.load()
        except FileNotFoundError:
            logger.error("%s is not a valid image path. Aborting.", img_path)
            return None, None
        except UnidentifiedImageError:
            logger.error("%s is not a valid image file. Aborting.", img_path)
            return None, None
        except OSError:
            logger.error("%s could not be opened.", img_path)
            return None, None

        logger.info("Running detection on image %s ...", img_path)

        img = img.convert("RGB")

        results = self.detection_pipeline.run_detection(
            img, AiModel.detection_threshold, filter_animals=False
        )

        # Blur non-animal detections if requested
        if AiModel.blur_non_animal_detections:
            self.blur_image_bounding_boxes(img, results, img_path)

        results = self.detection_pipeline.filter_animal_detections(results)

        detected_img_path = ""

        if len(results["detections"].xyxy) > 0 and save_detection_image:
            logger.info("Saving detection results...")
            results["img_id"] = img_path
            pw_utils.save_detection_images(
                results, os.path.join(".", "detection_output"), overwrite=False
            )
            detected_img_path = os.path.join("detection_output", os.path.basename(img_path))
        else:
            logger.info("No detected animals for %s. Removing image.", img_path)
            try:
                os.remove(img_path)
            except OSError:
                logger.warning("Could not remove %s", img_path)

        return results, detected_img_path

    def get_video_frames(self, video_path):
        """Method to extract frames from video."""
        try:
            video = cv2.VideoCapture(video_path)
            if not video.isOpened():
                logger.error("Error opening video file %s. Aborting.", video_path)
                return None, None
        except FileNotFoundError:
            logger.error("%s is not a valid video path. Aborting.", video_path)
            return None, None

        fps = video.get(cv2.CAP_PROP_FPS)
        if fps == 0:
            logger.error("Error reading video FPS. Aborting.")
            return None, None

        logger.debug("Video original FPS: %s", fps)

        downsample = max(int(round(fps / self.video_fps)), 1)

        logger.info("Effective FPS: %s", round(fps / downsample))

        # Initialize frame counter
        frame_count = 0
        while True:
            ret, frame = video.read()
            if not ret:
                break

            if frame_count % downsample:
                # Skip frames based on downsample value
                frame_count += 1
                continue

            # Convert frame to PIL image
            frame = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
            frame = Image.fromarray(frame)

            yield frame, frame_count
            frame_count += 1

    def save_preview_video(self, frames, output_path):
        """Save a sequence of PIL.Image frames as a video using OpenCV."""

        if not frames:
            raise ValueError("No frames to write to video.")

        first = np.array(frames[0].convert("RGB"))
        height, width = first.shape[:2]
        out = create_browser_compatible_video_writer(
            output_path=str(output_path),
            fps=self.video_fps,
            frame_size=(width, height),
        )

        for frame in frames:
            rgb_array = np.array(frame.convert("RGB"))
            bgr_array = cv2.cvtColor(rgb_array, cv2.COLOR_RGB2BGR)
            out.write(bgr_array)

        out.release()

    def classification_from_video_tracking(self, tracked_animals):
        """This method returns classification results from animal tracking out of video framing"""

        # Compute average accuracy per animal id (class_name, id)
        accuracy_data = defaultdict(list)

        for frame_tracked_animals in tracked_animals:
            for frame_tracked_animal in frame_tracked_animals:
                class_name, accuracy = frame_tracked_animal["classification"]
                animal_id = frame_tracked_animal["id"]
                key = (class_name, animal_id)
                accuracy_data[key].append(accuracy)

        classified_animals = [
            {
                "class_probs": {},
                "classification": [class_name, sum(accuracies) / len(accuracies)],
                "id": animal_id,
                "xyxy": [],
            }
            for (class_name, animal_id), accuracies in accuracy_data.items()
        ]
        return classified_animals

    def process_video_offline(
        self,
        video_path,
        classification=True,
        save_processed_video=False,
        save_snapshot=False,
        snapshot_species=(),
    ):
        """Method to run detection model on provided video.

        Args:
            video_path (str): Path to the input video.
            classification (bool): Whether to run classification.
            save_processed_video (bool): Whether to save the processed video.
            save_snapshot (bool): Whether to save a snapshot of the first detection.
            snapshot_species: Species to look for in classified frames: the snapshot is the first
                frame with any of them, otherwise the first one with a classified animal.

        Returns:
            tuple: (tracked_animals, output_video_path, snapshot_path, animals_count)
                output_video_path is empty if no animal is found in the entire video.
                animals_count is the number of tracked animals with classification, otherwise
                the highest number of animals detected in a single frame.
        """

        logger.debug("Selected detection device: %s", AiModel.detection_device)

        logger.info("Running detection on video %s ...", video_path)
        tracker = ObjectTracker(max_missed=self.max_missed_seconds * self.video_fps)

        frames = tuple(frame for frame, _ in self.get_video_frames(video_path))
        tracked_animals = []

        # Run the detection model on the video frames
        detection_lists = self.detection_pipeline.run_detection(
            frames, AiModel.detection_threshold, filter_animals=False
        )

        # Blur non-animal detections if requested
        # if AiModel.blur_non_animal_detections:
        #     for img, results in zip(frames, detection_lists):
        #         self.blur_image_bounding_boxes(img, results, img_path)

        filtered_detection_lists = [
            self.detection_pipeline.filter_animal_detections(results) for results in detection_lists
        ]

        preview_frames = []
        output_video_path = ""
        snapshot_path = None
        snapshot_saved = False  # Flag to save only the first detection/classification image
        species_snapshot_saved = False  # Same as above, for the species to look for

        if classification:
            logger.info("Running classification on video %s ...", video_path)
            # Classify detected animals on all frames
            classification_lists = self.detection_pipeline.classify(
                frames, filtered_detection_lists, AiModel.classification_threshold
            )
            if not any(classification_lists):
                # No animal classified in entire video, abort processing.
                logger.info("No animal classified.")
                return [], "", "", 0

            for frame, detected_animals, classified_animals in zip(
                frames, detection_lists, classification_lists
            ):
                if not frame:
                    logger.warning("Invalid frame while classifying video frames. Skipping it.")
                    continue

                if not classified_animals:
                    # No animal detected in current frame, keep original frame for video dump
                    classified_frame = frame
                    # Let the tracker forget the animals which are missing for too long
                    tracker.update([], (frame.height, frame.width))
                else:
                    array_ = np.array(frame)
                    tracked_animal = tracker.update(classified_animals, array_.shape[:2])
                    tracked_animals.append(tracked_animal)

                    classified_frame = self.build_classification_square(
                        frame, classified_animals, "", True
                    )

                if save_processed_video:
                    # If frame does not contain classification keep original frame
                    # to build output video
                    if AiModel.blur_non_animal_detections:
                        classified_frame = self.blur_image_bounding_boxes(
                            classified_frame, detected_animals
                        )
                    preview_frames.append(classified_frame if classified_frame else frame)

                # Save snapshot of first classification, replaced by the first one with the
                # species to look for (if any)
                has_species = any(
                    animal["classification"][0] in snapshot_species for animal in classified_animals
                )
                if (
                    save_snapshot
                    and classified_animals
                    and classified_frame
                    and (not snapshot_saved or (has_species and not species_snapshot_saved))
                ):
                    snapshot_path = self._save_detection_snapshot(
                        video_path=video_path, frame=classified_frame, classification=True
                    )
                    snapshot_saved = True
                    species_snapshot_saved = has_species
                    logger.debug("Animal classification snapshot saved: %s", snapshot_path)

            animals_count = len(
                {animal["id"] for frame_animals in tracked_animals for animal in frame_animals}
            )

            if preview_frames:
                logger.info("Saving classification video...")
                output_video_path = (
                    Path("classification_output") / f"{Path(video_path).stem}_classified.mp4"
                )
        else:
            animals_count = max(
                (len(results["detections"]) for results in filtered_detection_lists), default=0
            )
            if not animals_count:
                # No animal detected in entire video, abort processing.
                logger.info("No animal detected in video.")
                return [], "", "", 0

            # Save detection frames
            if save_processed_video:
                for frame, filtered_detection_results, original_detection_results in zip(
                    frames, filtered_detection_lists, detection_lists
                ):

                    detection_frame = self.build_detection_square(frame, filtered_detection_results)
                    # If frame does not contain classification keep original frame
                    # to build output video
                    if AiModel.blur_non_animal_detections:
                        detection_frame = self.blur_image_bounding_boxes(
                            detection_frame, original_detection_results
                        )
                    preview_frames.append(detection_frame if detection_frame is not None else frame)

                    # Save snapshot of first detection
                    if (
                        save_snapshot
                        and not snapshot_saved
                        and len(filtered_detection_results["detections"])
                    ):
                        snapshot_path = self._save_detection_snapshot(
                            video_path=video_path, frame=detection_frame, classification=False
                        )
                        snapshot_saved = True
                        logger.debug("First animal detection saved: %s", snapshot_path)

                if preview_frames:
                    logger.info("Saving detection video...")
                    output_video_path = (
                        Path("detection_output") / f"{Path(video_path).stem}_detected.mp4"
                    )

        if preview_frames and save_processed_video:
            self.save_preview_video(preview_frames, output_video_path)

        return tracked_animals, str(output_video_path), snapshot_path, animals_count

    def _save_detection_snapshot(self, video_path, frame, classification=True):
        """Save a snapshot of the first detection.

        Args:
            video_path (str): Original video path.
            frame: Annotated frame to save (already contains bounding boxes).
            classification (bool): Whether this is from classification or detection.

        Returns:
            str: Path to the saved snapshot.
        """
        # Determine output directory based on mode
        output_dir = Path("classification_output" if classification else "detection_output")
        output_dir.mkdir(exist_ok=True)

        # Build snapshot filename
        video_stem = Path(video_path).stem
        snapshot_filename = f"{video_stem}_first_detection.jpg"
        snapshot_path = output_dir / snapshot_filename

        # Convert PIL Image to numpy array if needed, then save with cv2
        if isinstance(frame, Image.Image):
            frame_array = np.array(frame)
            # Convert RGB to BGR for cv2
            frame_array = cv2.cvtColor(frame_array, cv2.COLOR_RGB2BGR)
        else:
            frame_array = frame

        cv2.imwrite(str(snapshot_path), frame_array)

        return str(snapshot_path)

    def process_video(self, video_path, save_detection_image: bool, stop_requested=None):
        """Method to run detection model on provided video.

        Only frames with detected animals are returned. The optional stop_requested function
        is called before processing each frame: when it returns True, processing ends."""

        logger.debug("Selected detection device: %s", AiModel.detection_device)

        logger.info("Running detection on video %s ...", video_path)
        video_filename = os.path.basename(video_path)

        for frame, frame_count in self.get_video_frames(video_path):

            if stop_requested and stop_requested():
                return

            results = self.detection_pipeline.run_detection(
                frame, AiModel.detection_threshold, filter_animals=False
            )

            if AiModel.blur_non_animal_detections:
                frame = self.blur_image_bounding_boxes(frame, results)

            results = self.detection_pipeline.filter_animal_detections(results)

            if len(results["detections"].xyxy) > 0:
                if save_detection_image:
                    # Saving original video frame
                    logger.debug("Saving video frame...")
                    frame_path = os.path.join(
                        "video_frames", f"{video_filename}_frame_{frame_count}.jpg"
                    )

                    frame.save(frame_path)
                    # Saving the detection results
                    logger.info("Saving detection results for frame %s...", frame_count)
                    detected_img_path = os.path.join("detection_output", f"frame_{frame_count}.jpg")
                    # Needs to be saved first as save_detection_images expects a path inside results
                    frame.save(detected_img_path)
                    results["img_id"] = detected_img_path
                    yield results, detected_img_path, frame_path
                else:
                    yield results, None, None
            else:
                logger.info("No detected animals for frame %s. Skipping image.", frame_count)

    def classify(self, img_path, results, save_classification_crop=False):
        """Method to perform classification on detection result(s)."""

        logger.debug("Selected classification device: %s", AiModel.classification_device)

        if not results:
            logger.warning("No results to classify. Skipping classification.")
            return ""

        logger.info("Running classification on %s image...", img_path)

        try:
            img = Image.open(img_path)
            img.load()
        except FileNotFoundError:
            logger.error("%s is not a valid image path. Aborting.", img_path)
            return None, None
        except UnidentifiedImageError:
            logger.error("%s is not a valid image file. Aborting.", img_path)
            return None, None
        except OSError:
            logger.error("%s could not be opened.", img_path)
            return None, None

        img = img.convert("RGB")

        classified_animals = None
        classified_img_path = None
        if not (
            classified_animals := self.detection_pipeline.classify(
                img, results, AiModel.classification_threshold
            )
        ):
            logger.debug("No classified animals, skipping img crops saving.")
        else:
            if save_classification_crop:
                # Save classification image crops for debug purposes
                for classified_animal in classified_animals:
                    # Cropping detection result(s) from original image leveraging detected boxes
                    cropped_image = img.crop(classified_animal["xyxy"])
                    cropped_image_path = (
                        module_dir_path.parent.parent
                        / "classification_output"
                        / f"{classified_animal['id']}_cropped_image.jpg"
                    )
                    cropped_image.save(cropped_image_path)
                    logger.debug("Saved crop of image at %s.", cropped_image_path)

            classified_img_path = self.build_classification_square(
                img, classified_animals, Path(img_path).stem
            )
        return classified_img_path, classified_animals

    def build_classification_square(self, img, classified_animals, img_name, video_frame=False):
        """Build square on classified animals."""

        classified_image_path = ""
        classified_image = None

        # Build classification square
        orig_image = np.array(img)
        for animal in classified_animals:
            # Classification box attributes
            x1 = int(animal["xyxy"][0])
            y1 = int(animal["xyxy"][1])
            x2 = int(animal["xyxy"][2])
            y2 = int(animal["xyxy"][3])
            color = (255, 0, 0)
            classified_image_array = cv2.rectangle(orig_image, (x1, y1), (x2, y2), color, 2)

            # Round precision on classification score
            animal["classification"][1] = round(animal["classification"][1].item(), 2)

            # Draw black background rectangle to improve text readability.
            # Replicating Megadetector settings whenever possible.
            text = str(animal["classification"][0]) + " " + str(animal["classification"][1])
            font = cv2.FONT_HERSHEY_SIMPLEX
            text_scale = 1.5
            text_thickness = 2
            text_padding = 10

            text_x = x1 + text_padding
            text_y = y1 - text_padding
            text_width, text_height = cv2.getTextSize(
                text,
                font,
                text_scale,
                text_thickness,
            )[0]

            # Text background size is dependent on the size of the text
            text_background_x1 = x1
            text_background_y1 = y1 - 2 * text_padding - text_height
            text_background_x2 = x1 + 2 * text_padding + text_width
            text_background_y2 = y1

            classified_image_array = cv2.rectangle(
                classified_image_array,
                (text_background_x1, text_background_y1),
                (text_background_x2, text_background_y2),
                color,
                cv2.FILLED,
            )

            # Add label to classification rectangle
            cv2.putText(
                classified_image_array,
                text,
                (text_x, text_y),
                font,
                text_scale,
                (0, 0, 0),
                text_thickness,
                cv2.LINE_AA,
            )
            classified_image = Image.fromarray(classified_image_array)

        # Save classified image
        if video_frame:
            return classified_image
        else:
            classified_image_path = (
                module_dir_path.parent.parent
                / "classification_output"
                / f"classified_{img_name}.jpg"
            ).resolve()
            classified_image.save(classified_image_path)
            return str(classified_image_path)

    def build_detection_square(self, frame, detection_results):
        """
        Return detected images with bounding boxes and labels annotated.
        """
        box_annotator = sv.BoxAnnotator(thickness=4)
        lab_annotator = sv.LabelAnnotator(text_color=sv.Color.BLACK, text_thickness=4, text_scale=2)

        image_np = np.array(frame)

        if isinstance(detection_results, list):
            for entry in detection_results:
                image_np = lab_annotator.annotate(
                    scene=box_annotator.annotate(
                        scene=image_np,
                        detections=entry["detections"],
                    ),
                    detections=entry["detections"],
                    labels=entry["labels"],
                )
        else:
            image_np = lab_annotator.annotate(
                scene=box_annotator.annotate(
                    scene=image_np,
                    detections=detection_results["detections"],
                ),
                detections=detection_results["detections"],
                labels=detection_results["labels"],
            )

        return Image.fromarray(image_np)
