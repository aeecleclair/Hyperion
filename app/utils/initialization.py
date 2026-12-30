import asyncio
import logging
import os
import uuid
from collections.abc import Callable
from typing import ParamSpec, TypeVar

import psutil
import redis.asyncio as redis
from pydantic import ValidationError
from sqlalchemy import Connection, MetaData, delete, select
from sqlalchemy.engine import Engine, create_engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

from app.core.core_endpoints import models_core
from app.core.groups import models_groups
from app.core.groups.groups_type import AccountType
from app.core.permissions import models_permissions
from app.core.schools import models_schools
from app.core.utils.config import Settings
from app.types import core_data
from app.types.exceptions import (
    CoreDataNotFoundError,
)
from app.types.sqlalchemy import Base
from app.utils.tools import execute_async_or_sync_method

# These utils are used at startup to run database initializations & migrations


def get_sync_db_engine(settings: Settings) -> Engine:
    """
    Create a synchronous database engine
    """
    poolClass = None
    if bool(settings.SQLITE_DB):
        SQLALCHEMY_DATABASE_URL = f"sqlite:///./{settings.SQLITE_DB}"
    else:
        SQLALCHEMY_DATABASE_URL = f"postgresql+psycopg://{settings.POSTGRES_USER}:{settings.POSTGRES_PASSWORD}@{settings.POSTGRES_HOST}/{settings.POSTGRES_DB}"
        if settings.USE_NULL_POOL:
            poolClass = NullPool

    return create_engine(
        SQLALCHEMY_DATABASE_URL,
        poolclass=poolClass,
        echo=settings.DATABASE_DEBUG,
    )


def create_group_permission_sync(
    group_id: str,
    permission_name: str,
    db: Session,
) -> None:
    """
    Create a new group permission in database
    """
    db.add(
        models_permissions.CorePermissionGroup(
            group_id=group_id,
            permission_name=permission_name,
        ),
    )
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise


def create_account_type_permission_sync(
    account_type: AccountType,
    permission_name: str,
    db: Session,
) -> None:
    """
    Create a new account type permission in database
    """
    db.add(
        models_permissions.CorePermissionAccountType(
            account_type=account_type,
            permission_name=permission_name,
        ),
    )
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise


def get_group_by_id_sync(group_id: str, db: Session) -> models_groups.CoreGroup | None:
    """
    Return group with id from database
    """
    result = db.execute(
        select(models_groups.CoreGroup).where(
            models_groups.CoreGroup.id == group_id,
        ),  # needed to load the members from the relationship
    )
    return result.scalars().first()


def create_group_sync(
    group: models_groups.CoreGroup,
    db: Session,
) -> models_groups.CoreGroup:
    """
    Create a new group in database and return it
    """
    db.add(group)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise
    else:
        return group


def get_core_data_crud_sync(schema: str, db: Session) -> models_core.CoreData | None:
    """
    Return core data with schema from database
    """
    result = db.execute(
        select(models_core.CoreData).where(models_core.CoreData.schema == schema),
    )
    return result.scalars().first()


def set_core_data_crud_sync(
    core_data: models_core.CoreData,
    db: Session,
) -> models_core.CoreData:
    """
    Set core data in database and return it
    """
    db.add(core_data)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise
    else:
        return core_data


def get_school_by_id_sync(
    school_id: uuid.UUID,
    db: Session,
) -> models_schools.CoreSchool | None:
    """
    Return group with id from database
    """
    result = db.execute(
        select(models_schools.CoreSchool).where(
            models_schools.CoreSchool.id == school_id,
        ),
    )
    return result.scalars().first()


def create_school_sync(
    school: models_schools.CoreSchool,
    db: Session,
) -> models_schools.CoreSchool:
    """
    Create a new group in database and return it
    """
    db.add(school)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise
    else:
        return school


def clean_permissions_sync(db: Session, permssion_list: list[str]) -> None:
    """
    Delete all unused permissions in the database
    """
    db.execute(
        delete(models_permissions.CorePermissionGroup).where(
            models_permissions.CorePermissionGroup.permission_name.notin_(
                permssion_list,
            ),
        ),
    )
    db.commit()


def delete_core_data_crud_sync(schema: str, db: Session) -> None:
    """
    Delete core data with schema from database
    """
    db.execute(
        delete(models_core.CoreData).where(models_core.CoreData.schema == schema),
    )
    db.commit()


CoreDataClass = TypeVar("CoreDataClass", bound=core_data.BaseCoreData)


def get_core_data_sync[CoreDataClass: core_data.BaseCoreData](
    core_data_class: type[CoreDataClass],
    db: Session,
) -> CoreDataClass:
    """
    Access the core data stored in the database, using the name of the class `core_data_class`.
    If the core data does not exist, it returns a new instance of `core_data_class`, including its default values, or raise a CoreDataNotFoundError.
    `core_data_class` should be a class extending `BaseCoreData`.

    This method should be called using the class object, and not an instance of the class:
    ```python
    await get_core_data(ExempleCoreData, db)
    ```

    See `BaseCoreData` for more information.
    """
    # `core_data_class` contains the class object, and not an instance of the class.
    # We can call `core_data_class.__name__` to get the name of the class
    schema_name = core_data_class.__name__
    core_data_model = get_core_data_crud_sync(
        schema=schema_name,
        db=db,
    )

    if core_data_model is None:
        # Return default values
        try:
            return core_data_class()
        except ValidationError as error:
            # If creating a new instance of the class raises a ValidationError, it means that the class does not have default values
            # We should then raise an exception
            raise CoreDataNotFoundError() from error

    return core_data_class.model_validate_json(
        core_data_model.data,
        strict=True,
    )


def set_core_data_sync(
    core_data: core_data.BaseCoreData,
    db: Session,
) -> None:
    """
    Set the core data in the database using the name of the class `core_data` is an instance of.

    This method should be called using an instance of a class extending `BaseCoreData`:
    ```python
    example_core_data = ExempleCoreData()
    await get_core_data(example_core_data, db)
    ```

    See `BaseCoreData` for more information.
    """
    # `core_data` contains an instance of the class.
    # We call `core_data_class.__class__.__name__` to get the name of the class
    schema_name = core_data.__class__.__name__

    core_data_model = models_core.CoreData(
        schema=schema_name,
        data=core_data.model_dump_json(),
    )

    # We want to remove the old data
    delete_core_data_crud_sync(schema=schema_name, db=db)
    # And then add the new one
    set_core_data_crud_sync(core_data=core_data_model, db=db)


def drop_db_sync(conn: Connection):
    """
    Drop all tables in the database
    """
    # All tables should be dropped, including the alembic_version table
    # or Hyperion will think that the database is up to date and will not initialize it
    # when running tests a second time.
    # To let SQLAlchemy drop the alembic_version table, we created a AlembicVersion model.

    # `Base.metadata.drop_all(conn)` is only able to drop tables that are defined in models
    # This means that if a model is deleted, its table will never be dropped by `Base.metadata.drop_all(conn)`

    # Thus we construct a metadata object that reflects the database instead of only using models
    my_metadata: MetaData = MetaData(schema=Base.metadata.schema)
    my_metadata.reflect(bind=conn, resolve_fks=False)
    my_metadata.drop_all(bind=conn)


P = ParamSpec("P")
R = TypeVar("R")


async def use_lock_for_workers[**P, R](
    job_function: Callable[P, R],
    key: str,
    redis_client: redis.Redis | None,
    number_of_workers: int,
    logger: logging.Logger,
    unlock_key: str | None = None,
    *args: P.args,
    **kwargs: P.kwargs,
) -> None:
    """
    Aquires a Redis lock to ensure that `func` is only run once for all workers.

    - If the Redis client is not provided, the function will execute `job_function` only for the process that is chosen to initialize the app.
    - If `number_of_workers` is 1, the function will execute `job_function` directly, without acquiring a lock.

    Using `unlock_key` allows to wait for a worker to have finished executing `func` before continuing execution.
    If provided, the function will wait until this unlock key is set before continuing

    The job may be a sync or async function. This util will pass `kwargs` as arguments to the `job_function`.
    We assume that the function execution won't take more than 20 seconds.

    """

    if number_of_workers == 1:
        # There is only one child process, no lock is needed
        await execute_async_or_sync_method(job_function, *args, **kwargs)

    elif not isinstance(
        redis_client,
        redis.Redis,
    ):
        # If a Redis is not provided, we only let one chosen process execute the function
        if (
            os.getpid()
            == [
                process
                for process in psutil.Process(os.getppid()).children()
                if process.status() != psutil.STATUS_ZOMBIE
            ][-1].pid
        ):
            await execute_async_or_sync_method(job_function, *args, **kwargs)

    elif await redis_client.set(key, "1", nx=True, ex=120):
        # We acquired the lock, we execute the function
        logger.info(f"Running {getattr(job_function, '__name__', repr(job_function))}")

        await execute_async_or_sync_method(job_function, *args, **kwargs)

        if unlock_key is not None:
            # We set the unlock_key for other workers to resume operation
            await redis_client.set(unlock_key, "1")

            # After 60 seconds we remove the key for both performance and reloading issues
            # we assume other jobs won't take more than 60 seconds and will check this key before expiration
            await redis_client.expire(unlock_key, 60)

        # After 60 seconds we remove the key for both performance and reloading issues
        # we assume other jobs won't take more than 60 seconds and will check this key before expiration
        await redis_client.expire(key, 60)

    elif bool(unlock_key):
        # As an `unlock_key` is provided, we will wait until an other worker has finished executing `job_function`
        while await redis_client.get(unlock_key) is None:
            logger.debug(
                f"Waiting for {getattr(job_function, '__name__', repr(job_function))} to finish",
            )
            await asyncio.sleep(1)


def get_number_of_workers() -> int:
    """
    Get the number of active Hyperion workers
    """
    # We use the parent process to get the workers
    parent_pid = os.getppid()  # FastAPI master process
    parent_process = psutil.Process(parent_pid)
    workers = [
        p for p in parent_process.children() if p.status() != psutil.STATUS_ZOMBIE
    ]
    # We remove the parent process from the list of workers, as it does not process any job
    return len(workers) - 1
