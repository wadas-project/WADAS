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
# Date: 2025-01-04
# Description: database module.
import datetime
import glob
import logging
import os
import shutil
import subprocess
from abc import ABC, abstractmethod
from enum import Enum
from pathlib import Path

import keyring
from mariadb import OperationalError as mariadbOperationalerror
from pymysql import OperationalError as pymysqlOperationalError
from sqlalchemy import and_, create_engine, delete, select, text, update
from sqlalchemy.exc import IntegrityError, InterfaceError
from sqlalchemy.exc import OperationalError as SQLAlchemyOperationalError
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import sessionmaker

from wadas._version import __dbversion__
from wadas.domain.actuation_event import ActuationEvent
from wadas.domain.actuator import (
    Actuator,
    ActuatorBatteryStatus,
    ActuatorTemperatureStatus,
    Command,
)
from wadas.domain.camera import cameras
from wadas.domain.db_model import ActuationEvent as ORMActuationEvent
from wadas.domain.db_model import Actuator as ORMActuator
from wadas.domain.db_model import ActuatorBatteryStatus as ORMActuatorBattery
from wadas.domain.db_model import ActuatorTemperatureStatus as ORMActuatorTemperature
from wadas.domain.db_model import Base
from wadas.domain.db_model import Camera as ORMCamera
from wadas.domain.db_model import ClassifiedAnimals as ORMClassifiedAnimals
from wadas.domain.db_model import DBMetadata as ORMDBMetadata
from wadas.domain.db_model import DetectionEvent as ORMDetectionEvent
from wadas.domain.db_model import DeterrentActuator as ORMDeterrentActuator
from wadas.domain.db_model import FeederActuator as ORMFeederActuator
from wadas.domain.db_model import FTPCamera as ORMFTPCamera
from wadas.domain.db_model import RoadSignActuator as ORMRoadSignActuator
from wadas.domain.db_model import USBCamera as ORMUSBCamera
from wadas.domain.db_model import User as ORMUser
from wadas.domain.db_model import camera_actuator_association
from wadas.domain.detection_event import DetectionEvent
from wadas.domain.deterrent_actuator import DeterrentActuator
from wadas.domain.feeder_actuator import FeederActuator
from wadas.domain.ftp_camera import FTPCamera
from wadas.domain.roadsign_actuator import RoadSignActuator
from wadas.domain.usb_camera import USBCamera
from wadas.domain.utils import get_precise_timestamp

logger = logging.getLogger(__name__)
WADAS_DIR = Path(__file__).resolve().parents[2]


class DBMetadata:
    def __init__(self, description: str, project_uuid):
        self.version = __dbversion__
        self.applied_at = get_precise_timestamp()
        self.description = description
        self.project_uuid = project_uuid


class DBUser:
    def __init__(self, username, password, email, role):
        self.username = username
        self.password = password
        self.email = email
        self.role = role


class DataBase(ABC):
    """Base Class to handle DB object."""

    class DBTypes(Enum):
        SQLITE = "SQLite"
        MYSQL = "MySQL"
        MARIADB = "MariaDB"

    wadas_db = None  # Singleton instance of the database
    wadas_db_engine = None  # Singleton engine associated with the database
    max_reconn_retries = 3  # Max number of retry for re-connecting

    def __init__(self, host, enabled=True, version=__dbversion__):
        """Constructor is not public, no external code should call this directly"""

        if DataBase.wadas_db is not None:
            raise RuntimeError("Database instance already created.")

        self.host = host
        self.enabled = enabled
        self.version = version

    @classmethod
    def _create_instance(
        cls,
        db_type: DBTypes,
        host,
        port,
        username,
        database_name,
        enabled=True,
        version=__dbversion__,
    ):
        """Create the database instance."""

        if not host:
            return False

        # Create the appropriate database instance
        match db_type:
            case DataBase.DBTypes.MYSQL:
                return (
                    MySQLDataBase(host, port, username, database_name, enabled, version)
                    if (port and username and database_name)
                    else False
                )
            case DataBase.DBTypes.MARIADB:
                return (
                    MariaDBDataBase(host, port, username, database_name, enabled, version)
                    if (port and username and database_name)
                    else False
                )
            case DataBase.DBTypes.SQLITE:
                return SQLiteDataBase(host, enabled, version)
            case _:
                logger.error("Unsupported database type %s!", db_type)
                raise ValueError(f"Unsupported database type: {db_type}")

    @classmethod
    def initialize(
        cls,
        db_type: DBTypes,
        host,
        port,
        username,
        database_name,
        enabled=True,
        version=__dbversion__,
        log=True,
    ):
        """Initialize the singleton database instance."""

        if DataBase.wadas_db is not None:
            logger.error("Database is already initialized.")
            return False

        DataBase.wadas_db = cls._create_instance(
            db_type, host, port, username, database_name, enabled=enabled, version=version
        )
        if not DataBase.wadas_db:
            return False

        DataBase.wadas_db_engine = cls.get_engine()
        if log:
            logger.info("%s database initialized.", db_type.value)
        return True

    @classmethod
    def get_engine(cls):
        """
        Retrieve the singleton engine. If not initialized, raise an exception.

        :return: SQLAlchemy engine instance.
        """
        if DataBase.wadas_db_engine is None:
            if DataBase.wadas_db is None:
                logger.error("The database and db engine have not been initialized.")
                raise RuntimeError("The database and db engine have not been initialized.")
            else:
                logger.debug("Initializing engine...")
                DataBase.wadas_db_engine = (
                    create_engine(DataBase.wadas_db.get_connection_string())
                    if (DataBase.wadas_db.type == DataBase.DBTypes.SQLITE)
                    else create_engine(
                        DataBase.wadas_db.get_connection_string(),
                        pool_recycle=300,  # Recycle connection every 5 minutes (under MariaDB wait_timeout)
                        pool_pre_ping=True,  # Check if connection is still valid before use
                        # Fail fast: create_session() retries, and detection waits for it
                        connect_args={"connect_timeout": 5},
                    )
                )
        return DataBase.wadas_db_engine

    @classmethod
    def get_instance(cls):
        """
        Retrieve the singleton database instance.

        :return: The current database instance.
        """
        if DataBase.wadas_db is None:
            return None
        return DataBase.wadas_db

    @classmethod
    def get_enabled_db(cls):
        """Method that returns the db instance if enabled"""

        return db if (db := cls.get_instance()) and db.enabled else None

    @classmethod
    def destroy_instance(cls):
        """Destroy the current database instance and release resources."""

        logger.debug("Destroying db instance...")
        if DataBase.wadas_db_engine:
            try:
                DataBase.wadas_db_engine.dispose()
            except Exception:
                logger.warning("Failed to dispose the database engine.")
        DataBase.wadas_db_engine = None
        DataBase.wadas_db = None

    @classmethod
    def create_session(cls, retry_count=0):
        """Method to create a session to perform operations with the DB"""

        try:
            if engine := cls.get_engine():
                # If db is not SQLite, check engine status (SQLite has no pre-existing sessions)
                if DataBase.wadas_db.type != DataBase.DBTypes.SQLITE:
                    # If the connection fails, the retry below checks the new engine as well
                    with engine.connect() as connection:
                        if connection.invalidated:
                            logger.warning("Connection invalidated, disposing engine...")
                            engine.dispose()
                            DataBase.wadas_db_engine = None  # Force new engine
                            engine = cls.get_engine()

                Session = sessionmaker(bind=engine)
                return Session()
            else:
                logger.error("Unable to create a session as DB engine is not initialized.")
                return None
        except (
            InterfaceError,
            SQLAlchemyOperationalError,
            mariadbOperationalerror,
            pymysqlOperationalError,
        ):
            if retry_count < cls.max_reconn_retries:
                logger.warning(
                    "Database connection lost. Retrying... (%s/%s)",
                    retry_count + 1,
                    cls.max_reconn_retries,
                )
                if DataBase.wadas_db_engine:
                    DataBase.wadas_db_engine.dispose()
                DataBase.wadas_db_engine = None  # Force creation of new engine at next attempt
                return cls.create_session(retry_count=retry_count + 1)  # Retry to create session
            else:
                logger.error("Max retries reached. Could not create a session.")
                return None
        except Exception:
            logger.exception("An unexpected error occurred while creating a session")
            return None

    @classmethod
    def get_db_uuid(cls):
        """Method to return uuid from database"""

        if session := cls.create_session():
            try:
                result = session.query(ORMDBMetadata.project_uuid).first()
                return result[0] if result else None
            except Exception:
                return None
            finally:
                session.close()
        else:
            return None

    @classmethod
    def get_db_version(cls):
        """Method to return version from db"""

        if session := cls.create_session():
            try:
                result = session.query(ORMDBMetadata.version).first()
                return result[0] if result else None
            except Exception:
                return None
            finally:
                session.close()
        else:
            return None

    @classmethod
    def run_query(cls, stmt):
        """Generic method to run a query starting from a statement as input and handling
        exceptions (if any)."""

        logger.debug("Running query: %s", stmt)
        if session := cls.create_session():
            try:
                session.execute(stmt)
                session.commit()
                return True
            except SQLAlchemyError:
                # Rollback the transaction in case of an error
                session.rollback()
                logger.exception(
                    "SQLAlchemy error occurred while running the query: %s.", str(stmt)
                )
            except InterfaceError:
                session.rollback()
                logger.error("Database connection lost. Query operation failed.")
            except Exception:
                # Handle other unexpected errors
                session.rollback()
                logger.exception(
                    "SQLAlchemy error occurred while running the query: %s.", str(stmt)
                )
            finally:
                session.close()
        else:
            logger.error("DB session not initialized.")
        return False

    @classmethod
    def insert_into_db(cls, domain_object):
        """Method to insert a WADAS object into the db.
        Returns True if the object has been inserted, False otherwise."""

        logger.debug("Inserting <%s> object into db...", type(domain_object))
        if session := cls.create_session():
            try:
                foreign_key = []
                if isinstance(domain_object, DetectionEvent):
                    # If Camera associated to the detection event is not in db abort insertion
                    foreign_key.append(
                        session.query(ORMCamera.db_id)
                        .filter(
                            and_(
                                ORMCamera.camera_id == domain_object.camera_id,
                                ORMCamera.deletion_date.is_(None),
                            )
                        )
                        .scalar()
                    )
                    if not foreign_key:
                        logger.error(
                            "Unable to add Detection event into db as %s "
                            "camera id is not found in db.",
                            domain_object.camera_id,
                        )
                        return False

                if isinstance(domain_object, ActuationEvent):
                    # If Actuator associated to the actuation event is not in db abort insertion
                    foreign_key.append(
                        session.query(ORMActuator.db_id)
                        .filter(
                            and_(
                                ORMActuator.actuator_id == domain_object.actuator_id,
                                ORMActuator.deletion_date.is_(None),
                            )
                        )
                        .scalar()
                    )
                    if not foreign_key:
                        logger.error(
                            "Unable to add Actuation event into db as %s actuator id is not found"
                            " in db.",
                            domain_object.actuator_id,
                        )
                        return False
                    # If detection event associated to the actuation event is not in db
                    # abort insertion
                    foreign_key.append(cls.get_detection_event_id(domain_object.detection_event))
                    if not foreign_key[1]:
                        logger.error(
                            "Unable to add Actuation event into db as %s detection event id is not"
                            " found in db.",
                            domain_object.detection_event,
                        )
                        return False

                if isinstance(domain_object, ActuatorBatteryStatus):
                    # Check that actuator exists
                    actuator_fk = (
                        session.query(ORMActuator.db_id)
                        .filter(
                            and_(
                                ORMActuator.actuator_id == domain_object.actuator_id,
                                ORMActuator.deletion_date.is_(None),
                            )
                        )
                        .scalar()
                    )
                    if not actuator_fk:
                        logger.error(
                            "Unable to add Battery status into db as %s actuator id is not found",
                            domain_object.actuator_id,
                        )
                        return False
                    foreign_key.append(actuator_fk)

                if isinstance(domain_object, ActuatorTemperatureStatus):
                    # Check that actuator exists
                    actuator_fk = (
                        session.query(ORMActuator.db_id)
                        .filter(
                            and_(
                                ORMActuator.actuator_id == domain_object.actuator_id,
                                ORMActuator.deletion_date.is_(None),
                            )
                        )
                        .scalar()
                    )
                    if not actuator_fk:
                        logger.error(
                            "Unable to add Temperature status into db as %s actuator"
                            " id is not found",
                            domain_object.actuator_id,
                        )
                        return False
                    foreign_key.append(actuator_fk)

                orm_object = DataBase.domain_to_orm(domain_object, foreign_key)
                session.add(orm_object)
                session.flush()

                # If instance is a camera, handle relationship with actuators
                if isinstance(domain_object, FTPCamera) or isinstance(domain_object, USBCamera):
                    for actuator in domain_object.actuators:
                        orm_actuator = (
                            session.query(ORMActuator).filter_by(actuator_id=actuator.id).first()
                        )
                        if orm_actuator:
                            orm_object.actuators.append(orm_actuator)

                if isinstance(domain_object, DetectionEvent) and domain_object.classified_animals:
                    for classified_animal in domain_object.classified_animals:
                        classification = classified_animal.get("classification")
                        if not classification:
                            continue

                        session.add(
                            ORMClassifiedAnimals(
                                detection_event_id=orm_object.db_id,
                                classified_animal=classification[0],
                                probability=classification[1],
                            )
                        )

                session.commit()
                logger.debug(
                    "Object '%s' successfully added to the db!", type(domain_object).__name__
                )
                return True
            except IntegrityError:
                session.rollback()  # Cancel modifications in case of error
                logger.exception(
                    "Error while inserting object %s into db.", type(domain_object).__name__
                )
            except InterfaceError:
                session.rollback()
                logger.exception("Database connection lost. Insert operation failed.")
            except Exception:
                # Any other error (e.g., locked db) must not stop the caller
                session.rollback()
                logger.exception(
                    "Unexpected error while inserting object %s into db.",
                    type(domain_object).__name__,
                )
            finally:
                session.close()
        else:
            logger.error("Failed to insert object into db as session could not been created.")
        return False

    def update_db_version(self):
        """Method to update database version."""

        failed = False
        cur_db_version = DataBase.get_db_version()
        cur_db = DataBase.get_instance()

        try:
            backup_file = cur_db.backup()

            # Update db from a given version
            if cur_db_version <= "v0.9.7":
                DataBase.run_query(
                    text("ALTER TABLE actuation_events ADD COLUMN command_response BOOLEAN NULL;")
                )
                DataBase.run_query(
                    text(
                        "ALTER TABLE actuation_events ADD COLUMN "
                        "command_response_message TEXT NULL;"
                    )
                )
                DataBase.run_query(
                    text(
                        """
                        CREATE TABLE IF NOT EXISTS actuator_battery_status (
                            actuator_id VARCHAR(64) NOT NULL,
                            time_stamp DATETIME(6) NOT NULL,
                            voltage FLOAT NULL,
                            PRIMARY KEY (actuator_id, time_stamp)
                        );
                        """
                    )
                )
                DataBase.run_query(
                    text(
                        """
                        CREATE TABLE IF NOT EXISTS actuator_temperature_status (
                            actuator_id VARCHAR(64) NOT NULL,
                            time_stamp DATETIME(6) NOT NULL,
                            temperature FLOAT NULL,
                            humidity FLOAT NULL,
                            PRIMARY KEY (actuator_id, time_stamp)
                        );
                        """
                    )
                )
            elif cur_db_version <= "v1.0.0.a5":
                DataBase.run_query(
                    text("ALTER TABLE actuator_battery_status ADD COLUMN temperature FLOAT NULL;")
                )
                DataBase.run_query(
                    text("ALTER TABLE actuator_battery_status ADD COLUMN humidity FLOAT NULL;")
                )

            DataBase.run_query(text(f"UPDATE db_metadata SET version='{__dbversion__}';"))
            logger.info("Database updated from %s to %s", cur_db_version, __dbversion__)
        except Exception:
            logger.exception("Unable to update db to latest version.")
            failed = True
            raise
        finally:
            if failed and backup_file and self.db_type == DataBase.DBTypes.SQLITE:
                logger.warning("Restoring DB from backup due to failure...")
                try:
                    self.restore_db(backup_file)
                    logger.info("DB successfully restored from backup")
                except Exception:
                    logger.exception("Restore failed! Manual intervention required.")

    def update_detection_event(cls, detection_event: DetectionEvent):
        """Update fields of a detection_events record in db.
        This is typically the case when classification details
        into an existing detection event object.
        """

        logger.debug("Updating detection event db entry...")
        if session := cls.create_session():
            try:
                # Retrieve the db id of the updated detection event
                detection_event_db_id = cls.get_detection_event_id(detection_event)
                if not detection_event_db_id:
                    logger.error(
                        "Unable to update detection event as detection event not found in db."
                    )
                    return

                # Update detection_event table
                stmt = (
                    update(ORMDetectionEvent)
                    .where(and_(ORMDetectionEvent.db_id == detection_event_db_id))
                    .values(
                        classification=detection_event.classification,
                        classification_img_path=detection_event.classification_media_path,
                    )
                )
                cls.run_query(stmt)

                if detection_event_db_id:
                    # Create ClassifiedAnimals table entries and link them with detection event
                    for classified_animal in detection_event.classified_animals:
                        orm_obj = ORMClassifiedAnimals(
                            detection_event_id=detection_event_db_id,  # Link to det event by ID
                            classified_animal=classified_animal["classification"][0],
                            probability=classified_animal["classification"][1],
                        )
                        session.add(orm_obj)
                    session.commit()

            except InterfaceError:
                session.rollback()
                logger.error("Database connection lost. Update operation failed.")
            except SQLAlchemyError:
                # Rollback the transaction in case of an error
                session.rollback()
                logger.exception("An error occurred while updating detection event into db.")
            except Exception:
                # Handle other unexpected errors
                session.rollback()
                logger.exception(
                    "Unexpected error occurred while updating detection event into db."
                )
            finally:
                session.close()
        else:
            logger.error(
                "Unable to update detection event into db as session could not be created."
            )

    @classmethod
    def update_camera(cls, camera, delete_camera=False):
        """Method to reflect camera fields update in db given a camera object"""

        if not cls.update_camera_by_db_id(
            cls.get_camera_id(camera.id), camera.enabled, delete_camera
        ):
            logger.error(
                "Unable to update camera. Camera ID %s not found or already deleted.", camera.id
            )

    @classmethod
    def update_camera_by_db_id(cls, camera_db_id, enabled, delete_camera=False):
        """Method to reflect camera fields update in db given a camera id"""

        logger.debug("Updating camera db entry...")

        if not camera_db_id:
            return False

        if delete_camera:
            deletion_date_time = get_precise_timestamp()
            stmt = (
                update(ORMCamera)
                .where(ORMCamera.db_id == camera_db_id)
                .values(deletion_date=deletion_date_time)
            )
            cls.run_query(stmt)
            # Delete camera association with actuators, if any
            stmt = delete(camera_actuator_association).where(
                camera_actuator_association.c.camera_id == camera_db_id
            )
            cls.run_query(stmt)
        else:
            stmt = update(ORMCamera).where(ORMCamera.db_id == camera_db_id).values(enabled=enabled)
            cls.run_query(stmt)
        return True

    @classmethod
    def update_actuator(cls, actuator, delete_actuator=False):
        """Method to reflect actuator fields update in db given an actuator object"""

        if not cls.update_actuator_by_db_id(
            cls.get_actuator_id(actuator.id), actuator.enabled, delete_actuator
        ):
            logger.error(
                "Unable to update actuator. Actuator ID %s not found or already deleted.",
                actuator.id,
            )

    @classmethod
    def update_actuator_by_db_id(cls, actuator_db_id, enabled, delete_actuator=False):
        """Method to reflect actuator fields update in db given an actuator id."""

        logger.debug("Updating actuator db entry...")

        if not actuator_db_id:
            return False

        if delete_actuator:
            deletion_date_time = get_precise_timestamp()
            stmt = (
                update(ORMActuator)
                .where(ORMActuator.db_id == actuator_db_id)
                .values(deletion_date=deletion_date_time)
            )
            cls.run_query(stmt)
            # Delete actuator association with cameras, if any
            stmt = delete(camera_actuator_association).where(
                camera_actuator_association.c.actuator_id == actuator_db_id
            )
            cls.run_query(stmt)
        else:
            stmt = (
                update(ORMActuator)
                .where(ORMActuator.db_id == actuator_db_id)
                .values(enabled=enabled)
            )
            cls.run_query(stmt)
        return True

    @classmethod
    def update_actuation_event(cls, command: Command):
        """Update command_response in ActuationEvent given actuator_id (resolved via DB)
        and time_stamp."""

        logger.debug(
            "Updating actuation event for actuator_id: %s, time_stamp: %s, response: %s",
            command.actuator_id,
            command.time_stamp,
            command.response,
        )

        # Get actuator db id from actuator name
        db_actuator_id = cls.get_actuator_id(command.actuator_id)
        if not db_actuator_id:
            logger.error("Invalid actuator id: %s (not found in DB)", command.actuator_id)
            return False

        if not command.time_stamp:
            logger.error("Invalid time_stamp: %s", command.time_stamp)
            return False

        stmt = (
            update(ORMActuationEvent)
            .where(
                ORMActuationEvent.actuator_id == db_actuator_id,
                ORMActuationEvent.time_stamp == command.time_stamp,
            )
            .values(
                command_response=command.response, command_response_message=command.response_message
            )
        )

        logger.debug("Running UPDATE stmt: %s", stmt)
        result = cls.run_query(stmt)

        if not result:
            logger.error(
                "Unable to update ActuationEvent. Actuator ID %s at %s not found.",
                db_actuator_id,
                command.time_stamp,
            )
            return False

        return True

    @classmethod
    def add_actuator_to_camera(cls, camera, actuator):
        """Method to add new actuator to a given camera actuators list."""

        if cls.get_instance():
            logger.debug("Adding actuator %s to camera %s in db.", actuator.id, camera.id)
            if session := cls.create_session():
                try:
                    # Retrieve camera and actuator db instances
                    camera = (
                        session.query(ORMCamera)
                        .filter(
                            and_(
                                ORMCamera.camera_id == camera.id, ORMCamera.deletion_date.is_(None)
                            )
                        )
                        .one()
                    )
                    actuator = (
                        session.query(ORMActuator)
                        .filter(
                            and_(
                                ORMActuator.actuator_id == actuator.id,
                                ORMActuator.deletion_date.is_(None),
                            )
                        )
                        .one()
                    )

                    # Add the actuator to the camera actuators list
                    camera.actuators.append(actuator)
                    session.commit()

                except InterfaceError:
                    session.rollback()
                    logger.error("Database connection lost. Add actuator operation failed.")
                except SQLAlchemyError:
                    # Rollback the transaction in case of an error
                    session.rollback()
                    logger.exception(
                        "SQLAlchemy error occurred while updating actuator "
                        "association to camera into db."
                    )
                except Exception:
                    # Handle other unexpected errors
                    session.rollback()
                    logger.exception(
                        "Unexpected error occurred while updating actuator "
                        "association to camera into db."
                    )
                finally:
                    session.close()
        else:
            logger.debug("No db configured, skipping actuator association insert.")

    @classmethod
    def remove_actuator_from_camera(cls, camera, actuator):
        """Remove an actuator from actuators list of a camera"""

        if cls.get_instance():
            logger.debug("Removing actuator %s from camera %s in db.", actuator.id, camera.id)
            # Retrieve camera and actuator db instances
            camera_db_id = cls.get_camera_id(camera.id)
            actuator_db_id = cls.get_actuator_id(actuator.id)

            stmt = delete(camera_actuator_association).where(
                and_(
                    camera_actuator_association.c.actuator_id == actuator_db_id,
                    camera_actuator_association.c.camera_id == camera_db_id,
                )
            )
            cls.run_query(stmt)
        else:
            logger.debug("Could not create db session, skipping actuator association insert.")

    @classmethod
    def get_camera_id(cls, camera_id):
        """Method to return camera database id (primary key)"""

        if session := cls.create_session():
            try:
                return (
                    session.query(ORMCamera.db_id)
                    .filter(
                        and_(
                            ORMCamera.camera_id == camera_id,
                            ORMCamera.deletion_date.is_(
                                None
                            ),  # Avoid to return id of deleted camera
                        )
                    )
                    .scalar()
                )  # Use scalar() to retrieve the value directly
            finally:
                session.close()
        else:
            logger.debug(
                "Could not get camera id %s since session has not been created.", camera_id
            )
            return None

    @classmethod
    def get_actuator_id(cls, actuator_id):
        """Method to return actuator database id (primary key)"""

        if session := cls.create_session():
            try:
                return (
                    session.query(ORMActuator.db_id)
                    .filter(
                        and_(
                            ORMActuator.actuator_id == actuator_id,
                            ORMActuator.deletion_date.is_(
                                None
                            ),  # Avoid to return id of deleted camera
                        )
                    )
                    .scalar()
                )
            finally:
                session.close()
        else:
            logger.debug(
                "Could not get actuator id %s since session has not been created.", actuator_id
            )
            return None

    @classmethod
    def get_detection_event_id(cls, detection_event: DetectionEvent):
        """Method to return detection event database id (primary key)"""

        if not (camera_db_id := cls.get_camera_id(detection_event.camera_id)):
            logger.error(
                "Unable to find Camera id %s while getting Detection event id.",
                detection_event.camera_id,
            )
            return None

        if session := cls.create_session():
            try:
                return (
                    session.query(ORMDetectionEvent.db_id)
                    .filter(
                        and_(
                            ORMDetectionEvent.camera_id == camera_db_id,
                            ORMDetectionEvent.time_stamp == detection_event.time_stamp,
                        )
                    )
                    .scalar()
                )  # Use scalar() to retrieve the value directly
            finally:
                session.close()
        else:
            logger.error(
                "Could not retrieve detection event id as connection could not be created."
            )
            return None

    @staticmethod
    def domain_to_orm(domain_object, foreign_key=None):
        """Convert a domain object to an ORM object."""

        if isinstance(domain_object, FTPCamera):
            return ORMFTPCamera(
                camera_id=domain_object.id,
                enabled=domain_object.enabled,
                ftp_folder=domain_object.ftp_folder,
                creation_date=get_precise_timestamp(),
            )
        elif isinstance(domain_object, USBCamera):
            return ORMUSBCamera(
                camera_id=domain_object.id,
                name=domain_object.name,
                enabled=domain_object.enabled,
                pid=domain_object.pid,
                vid=domain_object.vid,
                path=domain_object.path,
                creation_date=get_precise_timestamp(),
            )
        elif isinstance(domain_object, RoadSignActuator):
            return ORMRoadSignActuator(
                actuator_id=domain_object.id,
                enabled=domain_object.enabled,
                creation_date=get_precise_timestamp(),
            )
        elif isinstance(domain_object, FeederActuator):
            return ORMFeederActuator(
                actuator_id=domain_object.id,
                enabled=domain_object.enabled,
                creation_date=get_precise_timestamp(),
            )
        elif isinstance(domain_object, DeterrentActuator):
            return ORMDeterrentActuator(
                actuator_id=domain_object.id,
                enabled=domain_object.enabled,
                creation_date=get_precise_timestamp(),
            )
        elif isinstance(domain_object, ActuationEvent):
            actuator = Actuator.actuators.get(domain_object.actuator_id)

            if actuator is None:
                logger.error(
                    "Unable to find actuator ID '%s' in the pool of available actuators. Aborting.",
                    domain_object.actuator_id,
                )
                return None

            try:
                Commands = actuator.__class__.Commands
                cmd = Commands(domain_object.command)
            except AttributeError:
                logger.error(
                    "Actuator class %s does not define a Commands enum. Aborting.",
                    actuator.__class__.__name__,
                )
                return None
            except ValueError:
                logger.error(
                    "Invalid command '%s' for actuator class %s. Aborting.",
                    domain_object.command,
                    actuator.__class__.__name__,
                )
                return None

            return ORMActuationEvent(
                actuator_id=foreign_key[0],
                time_stamp=domain_object.time_stamp,
                detection_event_id=foreign_key[1],
                command=cmd.value,
            )
        elif isinstance(domain_object, DetectionEvent):
            # Count detections before assignment as video classification does not provide this value
            detections = domain_object.detected_animals.get("detections")
            if detections is not None:
                num_detected = len(detections.xyxy)
            else:
                num_detected = domain_object.detected_animals.get("count", 0)

            return ORMDetectionEvent(
                camera_id=foreign_key[0],
                time_stamp=domain_object.time_stamp,
                original_image=domain_object.original_image,
                detection_img_path=domain_object.detection_media_path,
                detected_animals=num_detected,  # detected_animals count
                classification=domain_object.classification,
                classification_img_path=domain_object.classification_media_path,
            )
        elif isinstance(domain_object, DBMetadata):
            return ORMDBMetadata(
                version=domain_object.version,
                applied_at=domain_object.applied_at,
                description=domain_object.description,
                project_uuid=str(domain_object.project_uuid),
            )
        elif isinstance(domain_object, DBUser):
            return ORMUser(
                username=domain_object.username,
                password=domain_object.password,
                email=domain_object.email,
                role=domain_object.role,
                created_at=get_precise_timestamp(),
            )
        elif isinstance(domain_object, ActuatorBatteryStatus):
            return ORMActuatorBattery(
                actuator_id=foreign_key[0],
                time_stamp=domain_object.time_stamp,
                voltage=domain_object.voltage,
                temperature=domain_object.temperature,
                humidity=domain_object.humidity,
            )
        elif isinstance(domain_object, ActuatorTemperatureStatus):
            return ORMActuatorTemperature(
                actuator_id=foreign_key[0],
                time_stamp=domain_object.time_stamp,
                temperature=domain_object.temperature,
                humidity=domain_object.humidity,
            )
        else:
            raise ValueError(f"Unsupported domain object type: {type(domain_object).__name__}")

    @staticmethod
    def orm_to_domain(orm_object):
        """Convert an ORM object to a domain object."""

        try:
            if isinstance(orm_object, ORMFTPCamera):
                return FTPCamera(
                    id=orm_object.camera_id,
                    ftp_folder=orm_object.ftp_folder,
                    enabled=orm_object.enabled,
                )
            elif isinstance(orm_object, ORMUSBCamera):
                return USBCamera(
                    id=orm_object.camera_id,
                    name=orm_object.name,
                    enabled=orm_object.enabled,
                    pid=orm_object.pid,
                    vid=orm_object.vid,
                    path=orm_object.path,
                )
            elif isinstance(orm_object, ORMRoadSignActuator):
                return RoadSignActuator(id=orm_object.actuator_id, enabled=orm_object.enabled)
            elif isinstance(orm_object, ORMFeederActuator):
                return FeederActuator(id=orm_object.actuator_id, enabled=orm_object.enabled)
            elif isinstance(orm_object, ORMDeterrentActuator):
                return DeterrentActuator(id=orm_object.actuator_id, enabled=orm_object.enabled)
            else:
                raise ValueError(f"Unsupported ORM object type: {type(orm_object).__name__}")
        except AttributeError:
            logger.exception("Error mapping ORM object to domain.")
            raise

    @classmethod
    def populate_db(cls, uuid):
        """Method to create a db and optionally populate it with existing domain objects"""

        # Set db metadata
        db_metadata = DBMetadata("WADAS database", uuid)
        cls.insert_into_db(db_metadata)
        # Populate DB with existing cameras and actuators
        if Actuator.actuators:
            for actuator_id in Actuator.actuators:
                cls.insert_into_db(Actuator.actuators[actuator_id])
        if cameras:
            for camera in cameras:
                cls.insert_into_db(camera)

    @classmethod
    def sanitize_db(cls):
        """Method to align db tables with domain model"""

        if session := cls.create_session():
            try:
                # Check if actuators in model are reflected into db
                for actuator_id in Actuator.actuators:
                    cur_actuator = Actuator.actuators[actuator_id]
                    if actuator_db_id := cls.get_actuator_id(actuator_id):
                        # Check actuator attributes type, enabled
                        db_actuator = (
                            session.query(ORMActuator)
                            .filter(ORMActuator.db_id == actuator_db_id)
                            .one()
                        )
                        if db_actuator.type != cur_actuator.type:
                            # If type does not match, set to deleted the one in db
                            cls.update_actuator_by_db_id(actuator_db_id, db_actuator.enabled, True)
                            # Insert new actuator into db
                            cls.insert_into_db(cur_actuator)
                        if db_actuator.enabled != cur_actuator.enabled:
                            cls.update_actuator(cur_actuator, False)
                    else:
                        cls.insert_into_db(cur_actuator)

                # Check if cameras in model are reflected into db
                for camera in cameras:
                    if camera_db_id := cls.get_camera_id(camera.id):
                        db_camera = (
                            session.query(ORMCamera).filter(ORMCamera.db_id == camera_db_id).one()
                        )
                        if camera.type != db_camera.type:
                            cls.update_camera_by_db_id(camera_db_id, db_camera.enabled, True)
                            cls.insert_into_db(camera)
                        if camera.enabled != db_camera.enabled:
                            cls.update_camera(camera, False)
                        if camera.actuators != db_camera.actuators:
                            # Delete all associations for camera
                            stmt = delete(camera_actuator_association).where(
                                camera_actuator_association.c.camera_id == camera_db_id
                            )
                            cls.run_query(stmt)
                            # Pristine associations for camera
                            for actuator in camera.actuators:
                                actuator_db_id = cls.get_actuator_id(actuator.id)
                                stmt = camera_actuator_association.insert().values(
                                    camera_id=camera_db_id, actuator_id=actuator_db_id
                                )
                            cls.run_query(stmt)
                    else:
                        cls.insert_into_db(camera)

                # Check if actuators in db match the ones in domain
                actuator_ids = session.query(ORMActuator.actuator_id).all()
                actuator_ids_from_db = {actuator_id[0] for actuator_id in actuator_ids}
                db_extra_actuators_ids = actuator_ids_from_db - Actuator.actuators.keys()
                for extra_actuator_id in db_extra_actuators_ids:
                    deletion_date_time = get_precise_timestamp()
                    actuator_db_id = cls.get_actuator_id(extra_actuator_id)
                    stmt = (
                        update(ORMActuator)
                        .where(ORMActuator.db_id == actuator_db_id)
                        .values(deletion_date=deletion_date_time)
                    )
                    cls.run_query(stmt)
                    # Delete camera association with actuators, if any
                    stmt = delete(camera_actuator_association).where(
                        camera_actuator_association.c.actuator_id == extra_actuator_id
                    )
                    cls.run_query(stmt)

                # Check if cameras in db match the ones in domain
                camera_ids = session.query(ORMCamera.camera_id).all()
                camera_ids_from_db = {camera_id[0] for camera_id in camera_ids}
                camera_id_from_domain = {camera.id for camera in cameras}
                db_extra_camera_ids = camera_ids_from_db - camera_id_from_domain
                for extra_camera_id in db_extra_camera_ids:
                    deletion_date_time = get_precise_timestamp()
                    camera_db_id = cls.get_camera_id(extra_camera_id)
                    stmt = (
                        update(ORMCamera)
                        .where(ORMCamera.db_id == camera_db_id)
                        .values(deletion_date=deletion_date_time)
                    )
                    cls.run_query(stmt)
                    # Delete camera association with actuators, if any
                    stmt = delete(camera_actuator_association).where(
                        camera_actuator_association.c.camera_id == extra_camera_id
                    )
                    cls.run_query(stmt)

            except InterfaceError:
                session.rollback()
                logger.error("Database connection lost. Sanitize db operation failed.")
            except SQLAlchemyError:
                session.rollback()
                logger.exception("An error occurred while sanitizing the db.")
            except Exception:
                session.rollback()
                logger.exception("Unexpected error occurred while sanitizing the in db.")
            finally:
                session.close()
        else:
            logger.error("Could not sanitize db as session has not been created.")

    @classmethod
    def get_users(cls):
        """Method to retrieve users from db"""
        try:
            if session := DataBase.create_session():
                stmt = select(ORMUser.username, ORMUser.email, ORMUser.role)
                return session.execute(stmt)
            else:
                return None

        except InterfaceError:
            session.rollback()
            logger.error("Database connection lost. Query operation failed.")
        except Exception:
            logger.error("Please make sure db is healthy and properly configured.")
            return None
        finally:
            session.close()

    @classmethod
    def get_user_email_and_role(cls, username):
        """Method to retrieve user email and role from db"""

        try:
            if session := DataBase.create_session():
                stmt = select(ORMUser.email, ORMUser.role).where(ORMUser.username == username)
                return session.execute(stmt).fetchone()
            else:
                logger.error(
                    "Could not retrieve email and role for user %s since "
                    "session has not been created.",
                    username,
                )
                return None

        except InterfaceError:
            session.rollback()
            logger.error("Database connection lost. Query operation failed.")
        except SQLAlchemyError:
            logger.error("Could not fetch data for user '%s'.", username)
            return None
        finally:
            session.close()

    @classmethod
    def update_user_email(cls, username, email):
        """Method to update the email of a user in db"""

        try:
            if session := DataBase.create_session():
                # Update user email
                stmt = update(ORMUser).where(ORMUser.username == username).values(email=email)

                session.execute(stmt)
                session.commit()
                return True
            else:
                logger.error(
                    "Could not update email for user %s since session has not been created.",
                    username,
                )
                return False

        except InterfaceError:
            session.rollback()
            logger.error("Database connection lost. Update operation failed.")
        except SQLAlchemyError:
            session.rollback()
            logger.error("Could not update email for user '%s'.", username)
            return False
        finally:
            session.close()

    @classmethod
    def update_user_role(cls, username, role):
        """Method to update the role of a user in db"""

        try:
            if session := DataBase.create_session():
                # Update user role
                stmt = update(ORMUser).where(ORMUser.username == username).values(role=role)

                session.execute(stmt)
                session.commit()
                return True
            else:
                logger.error(
                    "Could not update role for user %s since session has not been created.",
                    username,
                )
                return False

        except InterfaceError:
            session.rollback()
            logger.error("Database connection lost. Update operation failed.")
        except SQLAlchemyError:
            session.rollback()
            logger.error("Could not update role for user '%s'.", username)
            return False
        finally:
            session.close()

    @classmethod
    def update_user_password(cls, username, hashed_password):
        """Method to update the password of a user in db"""

        try:
            if session := DataBase.create_session():
                # Update user password
                stmt = (
                    update(ORMUser)
                    .where(ORMUser.username == username)
                    .values(password=hashed_password)
                )

                session.execute(stmt)
                session.commit()
                return True
            else:
                logger.error(
                    "Could not update user %s password since session has not been created.",
                    username,
                )
                return False

        except InterfaceError:
            session.rollback()
            logger.error("Database connection lost. Update operation failed.")
        except SQLAlchemyError:
            session.rollback()
            logger.error("Could not update password for user '%s'.", username)
            return False
        finally:
            session.close()

    @classmethod
    def delete_user(cls, username):
        """Method to delete a given user from db."""

        try:
            if session := DataBase.create_session():
                stmt = delete(ORMUser).where(ORMUser.username == username)
                result = session.execute(stmt)

                if not result.rowcount:
                    logger.warning("Could not delete user '%s'.", username)
                    return False
                session.commit()
                return True
            else:
                logger.error(
                    "Could not delete user %s since session has not been created.", username
                )
                return None

        except InterfaceError:
            session.rollback()
            logger.error("Database connection lost. Delete user operation failed.")
        except SQLAlchemyError:
            session.rollback()
            logger.error("Could not delete user '%s'.", username)
            return False
        finally:
            session.close()

    @abstractmethod
    def get_connection_string(self):
        """Generate the connection string based on the database type."""

    @abstractmethod
    def backup(self):
        """Method to back up the database prior to updated or potentially destructive operations."""

    @abstractmethod
    def serialize(self):
        """Method to serialize DataBase object into file."""

    @classmethod
    def deserialize(cls, data):
        """Method to deserialize DataBase object from file."""

        # If db is already initialized, destroy it before new init.
        if cls.get_instance():
            cls.destroy_instance()

        cfg_db_type = data["type"]
        match cfg_db_type:
            case DataBase.DBTypes.SQLITE.value:
                db_type = DataBase.DBTypes.SQLITE
                return cls.initialize(
                    db_type,
                    data["host"],
                    None,
                    "",
                    "",
                    data["enabled"],
                    data["version"],
                )
            case DataBase.DBTypes.MYSQL.value:
                db_type = DataBase.DBTypes.MYSQL
            case DataBase.DBTypes.MARIADB.value:
                db_type = DataBase.DBTypes.MARIADB
            case _:
                logger.error("Wrong deserialized db type!")
                return False

        return cls.initialize(
            db_type,
            data["host"],
            data["port"],
            data["username"],
            data["database_name"],
            data["enabled"],
            data["version"],
        )


class MySQLDataBase(DataBase):
    """MySQL DataBase class"""

    def __init__(self, host, port, username, database_name, enabled=True, version=__dbversion__):
        super().__init__(host, enabled, version)
        self.type = DataBase.DBTypes.MYSQL
        self.port = port
        self.username = username
        self.database_name = database_name

    def get_password(self):
        """Retrieve the password from the keyring."""

        if not self.username:
            raise ValueError("Username must be defined to retrieve the password.")
        return keyring.get_password("WADAS_DB_MySQL", self.username)

    def get_connection_string(self):
        """Generate the connection string based on the database type."""

        password = self.get_password()
        if not self.database_name:
            raise ValueError("Database name is required for MySQL.")
        return (
            "mysql+pymysql://"
            f"{self.username}:{password}@{self.host}:{self.port}/{self.database_name}"
        )

    def create_database(self):
        """Method to create a new database with proper exception handling."""

        logger.info("Creating the database...")

        database_exists = False
        try:
            # Connect to MySQL server to check DB connection, credentials and db existence
            test_engine = create_engine(
                f"mysql+pymysql://{self.username}:{self.get_password()}@{self.host}:{self.port}",
                pool_recycle=300,
                pool_pre_ping=True,
            )

            with test_engine.connect() as conn:
                # Query to check if database exists already
                result = conn.execute(
                    text(
                        f"SELECT SCHEMA_NAME FROM INFORMATION_SCHEMA.SCHEMATA "
                        f"WHERE SCHEMA_NAME = '{self.database_name}'"
                    )
                )
                database_exists = result.fetchone() is not None

                if database_exists:
                    logger.info("Database '%s' already exists.", self.database_name)
                    return False
            test_engine.dispose()

        except (SQLAlchemyOperationalError, pymysqlOperationalError) as e:
            error_msg = str(e)

            # Handle connection refused errors
            if "Can't connect to" in error_msg or "10061" in error_msg or "2003" in error_msg:
                logger.error(
                    "Cannot connect to MySQL server on '%s:%s'. "
                    "Please verify that MySQL service is running.",
                    self.host,
                    self.port,
                )
                return False

            # Handle authentication errors
            if "Access denied" in error_msg:
                logger.error(
                    "Access denied for user '%s'@'%s'. "
                    "Please check username and password in keyring.",
                    self.username,
                    self.host,
                )
                return False

            # Other connection errors
            logger.error("Error connecting to MySQL server.")
            logger.debug(error_msg)
            return False

        except Exception:
            logger.exception("Unexpected error while verifying database existence.")
            return False

        # If database doesn't exist, try to create it
        if not database_exists:
            logger.info("Database does not exist. Creating it...")

            try:
                # Connect without specifying the database
                temp_engine = create_engine(
                    f"mysql+pymysql://{self.username}:{self.get_password()}"
                    f"@{self.host}:{self.port}",
                    pool_recycle=300,
                    pool_pre_ping=True,
                )

                with temp_engine.connect() as conn:
                    conn.execute(text(f"CREATE DATABASE IF NOT EXISTS {self.database_name}"))
                    conn.commit()
                    logger.info("Database '%s' successfully created.", self.database_name)

                temp_engine.dispose()

            except Exception:
                logger.exception("Unexpected error while creating database.")
                return False

        # Ready to create database tables
        try:
            # Dispose of old engine if it exists
            if DataBase.wadas_db_engine:
                DataBase.wadas_db_engine.dispose()
                DataBase.wadas_db_engine = None

            # Recreate engine with correct database
            DataBase.wadas_db_engine = create_engine(
                self.get_connection_string(), pool_recycle=300, pool_pre_ping=True
            )

            # Create tables
            Base.metadata.create_all(DataBase.wadas_db_engine)
            logger.info("Tables created successfully in '%s'.", self.database_name)

        except Exception:
            logger.exception("Error while creating the tables.")
            return False

        return True

    def backup(self):
        """Method to back up the database prior to updated or potentially destructive operations."""

        def find_mysql_dump():
            """
            Try to locate mysqldump executable.
            Priority:
            1. If mysqldump is already in PATH, use it.
            2. If running on Windows, try to detect it in
               'C:\\Program Files\\MySQL\\MySQL Server *\\bin'.
            3. Otherwise, raise FileNotFoundError.
            """
            # mysqldump is in PATH
            if exe := shutil.which("mysqldump"):
                return exe

            # Windows specific lookup with wildcard
            if os.name == "nt":  # Windows
                candidates = glob.glob(r"C:\Program Files\MySQL\MySQL Server *\bin\mysqldump.exe")
                if candidates:
                    candidates.sort()
                    return candidates[-1]  # pick the latest version installed

            # If Not found
            raise FileNotFoundError("Could not locate mysqldump executable.")

        outdir = WADAS_DIR / "mysqldb_backup"
        os.makedirs(outdir, exist_ok=True)

        ts = datetime.datetime.now().strftime("%Y%m%d%H%M%S")
        backup_file = os.path.join(outdir, f"{self.database_name}_backup_{ts}.sql")
        dump_exe = find_mysql_dump()

        cmd = [
            dump_exe,
            f"-h{self.host}",
            f"-P{self.port}",
            f"-u{self.username}",
            f"-p{self.get_password()}",
            "--routines",
            "--events",
            "--triggers",  # optional: include extra objects
            self.database_name,
        ]

        with open(backup_file, "w", encoding="utf-8") as f:
            subprocess.run(cmd, stdout=f, check=True)

        return backup_file

    def serialize(self):
        """Method to serialize MySQL DataBase object into file."""

        return {
            "host": self.host,
            "port": self.port,
            "type": self.type.value,
            "username": self.username,
            "database_name": self.database_name,
            "enabled": self.enabled,
            "version": self.version,
        }


class MariaDBDataBase(DataBase):
    """MariaDB DataBase class"""

    def __init__(self, host, port, username, database_name, enabled=True, version=__dbversion__):
        super().__init__(host, enabled, version)
        self.type = DataBase.DBTypes.MARIADB
        self.port = port
        self.username = username
        self.database_name = database_name

    def get_password(self):
        """Retrieve the password from the keyring."""

        if not self.username:
            raise ValueError("Username must be defined to retrieve the password.")
        return keyring.get_password("WADAS_DB_MariaDB", self.username)

    def get_connection_string(self, create=False):
        """Generate the connection string based on the database type."""
        password = self.get_password()

        if not self.database_name and not create:
            raise ValueError("Database name is required for MariaDB.")

        base_string = f"mariadb+pymysql://{self.username}:{password}@{self.host}:{self.port}"
        return base_string if create else f"{base_string}/{self.database_name}"

    def create_database(self):
        """Method to create a new database with proper exception handling."""

        logger.info("Creating the database...")

        database_exists = False
        try:
            # Connect to MariaDB server to check DB connection, credentials and db existence
            test_engine = create_engine(
                self.get_connection_string(create=True), pool_recycle=300, pool_pre_ping=True
            )

            with test_engine.connect() as conn:
                # Query to check if database exists already
                result = conn.execute(
                    text(
                        f"SELECT SCHEMA_NAME FROM INFORMATION_SCHEMA.SCHEMATA "
                        f"WHERE SCHEMA_NAME = '{self.database_name}'"
                    )
                )
                database_exists = result.fetchone() is not None

                if database_exists:
                    logger.info("Database '%s' already exists.", self.database_name)
                    return False
            test_engine.dispose()

        except (SQLAlchemyOperationalError, mariadbOperationalerror) as e:
            error_msg = str(e)

            # Handle connection refused errors
            if "Can't connect to" in error_msg or "10061" in error_msg:
                logger.error(
                    "Cannot connect to MariaDB server on '%s:%s'. "
                    "Please verify that MariaDB service is running.",
                    self.host,
                    self.port,
                )
                return False

            # Handle authentication errors
            if "Access denied" in error_msg:
                logger.error(
                    "Access denied for user '%s'@'%s'. "
                    "Please check username and password in keyring.",
                    self.username,
                    self.host,
                )
                return False

            # Other connection errors
            logger.error("Error connecting to MariaDB server.")
            logger.debug(error_msg)
            return False

        except Exception:
            logger.exception("Unexpected error while verifying database existence.")
            return False

        # If database doesn't exist, try to create it
        if not database_exists:
            logger.info("Database does not exist. Creating it...")

            try:
                # Connect without specifying the database
                temp_engine = create_engine(
                    self.get_connection_string(create=True), pool_recycle=300, pool_pre_ping=True
                )

                with temp_engine.connect() as conn:
                    conn.execute(text(f"CREATE DATABASE IF NOT EXISTS {self.database_name}"))
                    conn.commit()
                    logger.info("Database '%s' successfully created.", self.database_name)

                temp_engine.dispose()

            except Exception:
                logger.exception("Unexpected error while creating database.")
                return False

        # Ready to create database tables
        try:
            # Dispose of old engine if it exists
            if DataBase.wadas_db_engine:
                DataBase.wadas_db_engine.dispose()
                DataBase.wadas_db_engine = None

            # Recreate engine with correct database
            DataBase.wadas_db_engine = create_engine(
                self.get_connection_string(create=False), pool_recycle=300, pool_pre_ping=True
            )

            # Create tables
            Base.metadata.create_all(DataBase.wadas_db_engine)
            logger.info("Tables created successfully in '%s'.", self.database_name)

        except Exception:
            logger.exception("Error while creating the tables.")
            return False

        return True

    def backup(self):
        """Method to back up the database prior to updated or potentially destructive operations."""

        def find_mariadb_dump():
            """
            Try to locate mariadb-dump executable.
            Priority:
            1. If mariadb-dump is already in PATH, use it.
            2. If running on Windows, try to detect it in 'C:\\Program Files\\MariaDB *\\bin'.
            3. Otherwise, raise FileNotFoundError.
            """
            # Case 1: mariadb-dump is in PATH
            if exe := shutil.which("mariadb-dump"):
                return exe

            # Windows specific lookup with wildcard
            if os.name == "nt":  # Windows
                candidates = glob.glob(r"C:\Program Files\MariaDB *\bin\mariadb-dump.exe")
                if candidates:
                    candidates.sort()
                    return candidates[-1]  # pick the latest version installed

            # If Not found
            raise FileNotFoundError("Could not locate mariadb-dump executable.")

        outdir = WADAS_DIR / "mariadb_backup"
        os.makedirs(outdir, exist_ok=True)

        ts = datetime.datetime.now().strftime("%Y%m%d%H%M%S")
        backup_file = os.path.join(outdir, f"{self.database_name}_backup_{ts}.sql")
        dump_exe = find_mariadb_dump()

        cmd = [
            dump_exe,
            f"-h{self.host}",
            f"-P{self.port}",
            f"-u{self.username}",
            f"-p{self.get_password()}",
            "--routines",
            "--events",
            "--triggers",  # optional: include extra objects
            self.database_name,
        ]

        with open(backup_file, "w", encoding="utf-8") as f:
            subprocess.run(cmd, stdout=f, check=True)

        return backup_file

    def serialize(self):
        """Method to serialize MariaDB DataBase object into file."""

        return {
            "host": self.host,
            "port": self.port,
            "type": self.type.value,
            "username": self.username,
            "database_name": self.database_name,
            "enabled": self.enabled,
            "version": self.version,
        }


class SQLiteDataBase(DataBase):
    """SQLite DataBase class"""

    def __init__(self, host, enabled=True, version=__dbversion__):
        super().__init__(host, enabled, version)
        self.type = DataBase.DBTypes.SQLITE

    def get_connection_string(self):
        """Generate the connection string based on the database type."""

        return f"sqlite:///{self.host}"

    def create_database(self):
        """Method to create database by creating all tables"""

        if DataBase.wadas_db_engine:
            try:
                Base.metadata.create_all(DataBase.wadas_db_engine)
            except SQLAlchemyOperationalError:
                logger.exception("OperationalError during database creation.")
                return False
            except SQLAlchemyError:
                logger.exception("SQLAlchemyError during database creation.")
                return False
            except Exception:
                logger.exception("Unexpected error during database creation.")
                return False
            else:
                logger.info("SQLite Database created successfully.")
                return True
        else:
            logger.warning("Database engine is not initialized.")
            return False

    def backup(self):
        """Method to back up the database prior to updated or potentially destructive operations."""

        # Prepare
        outdir = WADAS_DIR / "sqlitedb_backup"
        outdir.mkdir(parents=True, exist_ok=True)

        ts = datetime.datetime.now().strftime("%Y%m%d%H%M%S")
        db_name = Path(self.host).stem
        backup_file = outdir / f"{db_name}.bak_{ts}.sqlite"

        # Copy
        shutil.copy2(self.host, backup_file)
        logger.info("SQLite backup created at %s", backup_file)

        return backup_file

    def serialize(self):
        """Method to serialize SQLite DataBase object into file."""

        return {
            "host": self.host,
            "type": self.type.value,
            "enabled": self.enabled,
            "version": self.version,
        }
