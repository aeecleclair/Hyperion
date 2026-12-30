"""File defining the Metadata. And the basic functions creating the database tables and calling the router"""

import asyncio
import logging
import time
import uuid
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING

import alembic.command as alembic_command
import alembic.config as alembic_config
import alembic.migration as alembic_migration
from anyio import Path
from calypsso import get_calypsso_app
from fastapi import FastAPI, HTTPException, Request, Response, status
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from fastapi.telemetry import TelemetryConfig
from opentelemetry.sdk.trace import TracerProvider
from sqlalchemy import text
from sqlalchemy.engine import Connection, Engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from app import api
from app.core.core_endpoints import coredata_core
from app.core.google_api.google_api import GoogleAPI
from app.core.groups import models_groups
from app.core.groups.groups_type import AccountType, GroupType
from app.core.notification.cruds_notification import get_notification_topic
from app.core.schools import models_schools
from app.core.schools.schools_type import SchoolType
from app.core.utils.config import Settings
from app.core.utils.log import LogConfig, RequestData
from app.dependencies import (
    disconnect_state,
    get_db,
    get_notification_manager,
    get_redis_client,
    init_state,
)
from app.module import all_modules, module_list, permissions_list
from app.types.exceptions import (
    ContentHTTPException,
    GoogleAPIInvalidCredentialsError,
)
from app.types.sqlalchemy import Base
from app.utils import initialization
from app.utils.auth.providers import AuthPermissions
from app.utils.communication.notifications import NotificationManager
from app.utils.profiling.telemetry_configuration import configure_telemetry
from app.utils.redis import limiter
from app.utils.state import LifespanState

if TYPE_CHECKING:
    from redis.asyncio import Redis

    from app.types.factory import Factory


# NOTE: We can not get loggers at the top of this file like we do in other files
# as the loggers are not yet initialized


def get_alembic_config(connection: Connection) -> alembic_config.Config:
    """
    Return the alembic configuration object in a synchronous way
    """
    alembic_cfg = alembic_config.Config("alembic.ini")
    alembic_cfg.attributes["connection"] = connection

    return alembic_cfg


def get_alembic_current_revision(connection: Connection) -> str | None:
    """
    Return the current revision of the database in a synchronous way

    NOTE: SQLAlchemy does not support `Inspection on an AsyncConnection`. If you have an AsyncConnection, the call to this method must be wrapped in a `run_sync` call to obtain a Connection.
    See https://alembic.sqlalchemy.org/en/latest/cookbook.html#programmatic-api-use-connection-sharing-with-asyncio for more information.
        Exemple usage:
        ```python
        async with engine.connect() as conn:
            await conn.run_sync(run_alembic_upgrade)
        ```
    """

    context = alembic_migration.MigrationContext.configure(connection)
    return context.get_current_revision()


def stamp_alembic_head(connection: Connection) -> None:
    """
    Stamp the database with the latest revision in a synchronous way

    NOTE: SQLAlchemy does not support `Inspection on an AsyncConnection`. If you have an AsyncConnection, the call to this method must be wrapped in a `run_sync` call to obtain a Connection.
    See https://alembic.sqlalchemy.org/en/latest/cookbook.html#programmatic-api-use-connection-sharing-with-asyncio for more information.
        Exemple usage:
        ```python
        async with engine.connect() as conn:
            await conn.run_sync(run_alembic_upgrade)
        ```
    """
    alembic_cfg = get_alembic_config(connection)
    alembic_command.stamp(alembic_cfg, "head")


def run_alembic_upgrade(connection: Connection) -> None:
    """
    Run the alembic upgrade command to upgrade the database to the latest version (`head`) in a synchronous way

    WARNING: SQLAlchemy does not support `Inspection on an AsyncConnection`. The call to Alembic must be wrapped in a `run_sync` call.
    See https://alembic.sqlalchemy.org/en/latest/cookbook.html#programmatic-api-use-connection-sharing-with-asyncio for more information.

    NOTE: SQLAlchemy does not support `Inspection on an AsyncConnection`. If you have an AsyncConnection, the call to this method must be wrapped in a `run_sync` call to obtain a Connection.
    See https://alembic.sqlalchemy.org/en/latest/cookbook.html#programmatic-api-use-connection-sharing-with-asyncio for more information.
        Exemple usage:
        ```python
        async with engine.connect() as conn:
            await conn.run_sync(run_alembic_upgrade)
        ```
    """

    alembic_cfg = get_alembic_config(connection)

    alembic_command.upgrade(alembic_cfg, "head")


def create_search_extensions(connection: Connection) -> None:
    """
    Create the PostgreSQL extensions and functions required by the model indexes.
    Must run before `Base.metadata.create_all`, because a fresh database skips the migrations.
    Every statement is idempotent, so it is safe to run on an existing database.
    """
    # Trigram-based text search
    connection.execute(text("CREATE EXTENSION IF NOT EXISTS pg_trgm;"))
    # Accent-insensitive text search
    connection.execute(text("CREATE EXTENSION IF NOT EXISTS unaccent;"))
    # Immutable wrapper around unaccent, required to use it in an index expression
    # Keep this definition strictly identical to the one in the Alembic migration
    connection.execute(
        text(
            """
            CREATE OR REPLACE FUNCTION f_unaccent(text) RETURNS text AS $$
            SELECT public.unaccent('public.unaccent', $1);
            $$ LANGUAGE sql IMMUTABLE PARALLEL SAFE STRICT;
            """,
        ),
    )


def update_db_tables(
    sync_engine: Engine,
    hyperion_error_logger: logging.Logger,
    drop_db: bool = False,
) -> None:
    """
    If the database is not initialized, create the tables and stamp the database with the latest revision.
    Otherwise, run the alembic upgrade command to upgrade the database to the latest version (`head`).

    if drop_db is True, we will drop all tables before creating them again

    This method requires a synchronous engine
    """

    try:
        # We have an Engine, we want to acquire a Connection
        with sync_engine.begin() as conn:
            if drop_db:
                initialization.drop_db_sync(conn)

            alembic_current_revision = get_alembic_current_revision(conn)

            if alembic_current_revision is None:
                # We generate the database using SQLAlchemy
                # in order not to have to run all migrations one by one
                # See https://alembic.sqlalchemy.org/en/latest/cookbook.html#building-an-up-to-date-database-from-scratch
                hyperion_error_logger.info(
                    "Startup: Database tables not created yet, creating them",
                )
                # We create the extensions and functions required by the model indexes
                create_search_extensions(conn)
                # Create all tables
                Base.metadata.create_all(conn)
                # We stamp the database with the latest revision so that
                # alembic knows that the database is up to date
                stamp_alembic_head(conn)
            else:
                hyperion_error_logger.info(
                    "Startup: Database tables already created, running migrations",
                    extra={
                        "alembic_current_revision": alembic_current_revision,
                    },
                )
                run_alembic_upgrade(conn)

            hyperion_error_logger.info("Startup: Database tables updated")
    except Exception as error:
        hyperion_error_logger.critical(
            "Startup: Could not create tables in the database",
            extra={
                "error": str(error),
            },
            exc_info=True,
        )
        raise


def initialize_groups(
    sync_engine: Engine,
    hyperion_error_logger: logging.Logger,
) -> None:
    """Add the necessary groups for account types"""

    hyperion_error_logger.info("Startup: Adding new groups to the database")
    with Session(sync_engine) as db:
        for group_type in GroupType:
            exists = initialization.get_group_by_id_sync(group_id=group_type, db=db)
            # We don't want to recreate the groups if they already exist
            if not exists:
                group = models_groups.CoreGroup(
                    id=group_type,
                    name=group_type.name,
                    description="Group type",
                )

                try:
                    initialization.create_group_sync(group=group, db=db)
                except IntegrityError as error:
                    hyperion_error_logger.critical(
                        "Startup: Could not add group in the database",
                        extra={
                            "group_name": group.name,
                            "group_id": group.id,
                            "error": str(error),
                        },
                        exc_info=True,
                    )


def initialize_schools(
    sync_engine: Engine,
    hyperion_error_logger: logging.Logger,
) -> None:
    """Add the necessary shools"""

    hyperion_error_logger.info("Startup: Adding new groups to the database")
    with Session(sync_engine) as db:
        for school in SchoolType:
            exists = initialization.get_school_by_id_sync(school_id=school.value, db=db)
            # We don't want to recreate the groups if they already exist
            if not exists:
                db_school = models_schools.CoreSchool(
                    id=school.value,
                    name=school.name,
                    email_regex="null",
                )

                try:
                    initialization.create_school_sync(school=db_school, db=db)
                except IntegrityError as error:
                    hyperion_error_logger.critical(
                        "Startup: Could not add school in the database",
                        extra={
                            "school_name": db_school.name,
                            "school_id": db_school.id,
                            "error": str(error),
                        },
                        exc_info=True,
                    )


async def run_factories(
    db: AsyncSession,
    settings: Settings,
    hyperion_error_logger: logging.Logger,
) -> None:
    """Run the factories to create default data in the database"""
    if not settings.USE_FACTORIES:
        return

    hyperion_error_logger.info("Startup: Factories enabled")
    # Importing the core_factory at the beginning of the factories.
    factories_list: list[Factory] = []
    for module in all_modules:
        if module.factory:
            factories_list.append(module.factory)
            hyperion_error_logger.info(
                "Startup: Module declares a factory",
                extra={
                    "module_root": module.root,
                    "factory_class": module.factory.__class__.__name__,
                    "factory_dependencies": module.factory.depends_on,
                },
            )
        else:
            hyperion_error_logger.warning(
                "Startup: Module does not declare a factory",
                extra={
                    "module_root": module.root,
                },
            )

    # We have to run the factories in a specific order to make sure the dependencies are met
    # For that reason, we will run the first factory that has no dependencies, after that we remove it from the list of the dependencies from the other factories
    # And we loop until there are no more factories to run and we use a boolean to avoid infinite loops with circular dependencies
    no_factory_run_during_last_loop = False
    ran_factories: list[type[Factory]] = []
    while len(factories_list) > 0 and not no_factory_run_during_last_loop:  # ty: ignore[redundant-condition-strict]
        no_factory_run_during_last_loop = True
        for factory in factories_list:
            if all(depend in ran_factories for depend in factory.depends_on):
                no_factory_run_during_last_loop = False
                # Check if the factory should be run
                if await factory.should_run(db):
                    hyperion_error_logger.info(
                        "Startup: Running factory",
                        extra={
                            "factory_class": factory.__class__.__name__,
                        },
                    )
                    try:
                        await factory.run(db, settings)
                    except Exception as error:
                        hyperion_error_logger.critical(
                            "Startup: Could not run factory",
                            extra={
                                "factory_class": factory.__class__.__name__,
                                "error": str(error),
                            },
                            exc_info=True,
                        )
                        raise
                else:
                    hyperion_error_logger.info(
                        "Startup: Factory is not necessary, skipping it",
                        extra={
                            "factory_class": factory.__class__.__name__,
                        },
                    )
                ran_factories.append(factory.__class__)
                factories_list.remove(factory)
                break
        if no_factory_run_during_last_loop:
            hyperion_error_logger.error(
                "Factories are not correctly configured, some factories are not running.",
            )
            break
    hyperion_error_logger.info("Startup: Factories have been run")


def initialize_module_visibility(
    sync_engine: Engine,
    hyperion_error_logger: logging.Logger,
) -> None:
    """Add the default module visibilities for Titan"""
    AUTH_PERMISSIONS_CONSTANT = [AuthPermissions.app, AuthPermissions.api]

    with Session(sync_engine) as db:
        module_awareness = initialization.get_core_data_sync(
            coredata_core.ModuleVisibilityAwareness,
            db,
        )
        new_modules = [
            module
            for module in module_list
            if module.root not in module_awareness.roots
        ]
        new_auth = [
            auth
            for auth in AUTH_PERMISSIONS_CONSTANT
            if auth.value not in module_awareness.roots
        ]
        # Is run to create default module visibilities or when the table is empty
        if new_modules or new_auth:
            hyperion_error_logger.info(
                "Startup: Some modules visibility or auth settings are empty, initializing them",
                extra={
                    "new_modules": [module.root for module in new_modules],
                    "new_auth": [auth.value for auth in new_auth],
                },
            )
            for module in new_modules:
                module_permissions = (
                    list(module.permissions) if bool(module.permissions) else []
                )
                access_permission = next(
                    (p for p in module_permissions if p.startswith("access_")),
                    None,
                )
                if bool(access_permission):
                    if module.default_allowed_groups_ids is not None:
                        for group_id in module.default_allowed_groups_ids:
                            try:
                                initialization.create_group_permission_sync(
                                    group_id=group_id,
                                    permission_name=access_permission,
                                    db=db,
                                )
                            except ValueError as error:
                                hyperion_error_logger.critical(
                                    "Startup: Could not add module visibility in the database",
                                    extra={
                                        "module_root": module.root,
                                        "permission_name": access_permission,
                                        "group_id": group_id,
                                        "error": str(error),
                                    },
                                    exc_info=True,
                                )
                    if module.default_allowed_account_types is not None:
                        for account_type in module.default_allowed_account_types:
                            try:
                                initialization.create_account_type_permission_sync(
                                    account_type=account_type,
                                    permission_name=access_permission,
                                    db=db,
                                )
                            except ValueError as error:
                                hyperion_error_logger.critical(
                                    "Startup: Could not add module visibility in the database",
                                    extra={
                                        "module_root": module.root,
                                        "permission_name": access_permission,
                                        "account_type": account_type,
                                        "error": str(error),
                                    },
                                    exc_info=True,
                                )
            for auth in new_auth:
                for account_type in list(AccountType):
                    try:
                        initialization.create_account_type_permission_sync(
                            account_type=account_type,
                            permission_name=auth,
                            db=db,
                        )
                    except ValueError as error:
                        hyperion_error_logger.critical(
                            "Startup: Could not add auth visibility in the database",
                            extra={
                                "auth": auth.value,
                                "account_type": account_type,
                                "error": str(error),
                            },
                            exc_info=True,
                        )
            initialization.set_core_data_sync(
                coredata_core.ModuleVisibilityAwareness(
                    roots=[module.root for module in module_list]
                    + AUTH_PERMISSIONS_CONSTANT,
                ),
                db,
            )
            hyperion_error_logger.info(
                "Startup: Modules visibility settings initialized",
                extra={
                    "new_modules": [module.root for module in new_modules],
                    "new_auth": [auth.value for auth in new_auth],
                },
            )
        else:
            hyperion_error_logger.info(
                "Startup: Modules visibility settings already initialized",
            )


async def initialize_notification_topics(
    db: AsyncSession,
    hyperion_error_logger: logging.Logger,
    notification_manager: NotificationManager,
) -> None:
    existing_topics = await get_notification_topic(db=db)
    existing_topics_id = [topic.id for topic in existing_topics]
    for module in all_modules:
        if bool(module.registred_topics):
            for registred_topic in module.registred_topics:
                if registred_topic.id not in existing_topics_id:
                    # We want to register this new topic
                    hyperion_error_logger.info(
                        "Startup: Registering new notification topic",
                        extra={
                            "topic_name": registred_topic.name,
                            "topic_id": registred_topic.id,
                        },
                    )
                    await notification_manager.register_new_topic(
                        topic_id=registred_topic.id,
                        name=registred_topic.name,
                        module_root=registred_topic.module_root,
                        topic_identifier=registred_topic.topic_identifier,
                        restrict_to_group_id=registred_topic.restrict_to_group_id,
                        restrict_to_members=registred_topic.restrict_to_members,
                        db=db,
                    )


def use_route_path_as_operation_id(route: APIRoute) -> str:
    """
    Simplify operation ID so that generated API clients have simpler function names.

    Theses names may be used by API clients to generate function names.
    The operation_id will have the format "method_path", like "get_users_me".

    See https://fastapi.tiangolo.com/advanced/path-operation-advanced-configuration/
    """
    if bool(route.methods):
        # The operation_id should be unique.
        # It is possible to set multiple methods for the same endpoint method but it's not considered a good practice.
        method = "_".join(route.methods)
        return method.lower() + route.path.replace("/", "_")
    return route.name


def init_db(
    settings: Settings,
    hyperion_error_logger: logging.Logger,
    drop_db: bool = False,
) -> None:
    """
    Init the database by creating the tables and adding the necessary groups

    The method will use a synchronous engine to create the tables and add the groups
    """
    # Initialize the sync engine
    sync_engine = initialization.get_sync_db_engine(settings=settings)

    # Update database tables
    update_db_tables(
        sync_engine=sync_engine,
        hyperion_error_logger=hyperion_error_logger,
        drop_db=drop_db,
    )

    # Initialize database tables
    initialize_groups(
        sync_engine=sync_engine,
        hyperion_error_logger=hyperion_error_logger,
    )

    # TODO: we may allow the following steps to be run by other workers
    # and may not need to wait for them
    # These two steps could use an async database connection
    initialize_schools(
        sync_engine=sync_engine,
        hyperion_error_logger=hyperion_error_logger,
    )
    initialize_module_visibility(
        sync_engine=sync_engine,
        hyperion_error_logger=hyperion_error_logger,
    )
    with Session(sync_engine) as db:
        initialization.clean_permissions_sync(db, permissions_list)


async def init_google_API(
    db: AsyncSession,
    settings: Settings,
) -> None:
    # Init Google API credentials

    google_api = GoogleAPI()

    if google_api.is_google_api_configured(settings):
        try:
            await google_api.get_credentials(db, settings)

        except GoogleAPIInvalidCredentialsError:
            # We expect this error to be raised if the credentials were never set before
            pass


async def test_configuration(
    settings: Settings,
    hyperion_error_logger: logging.Logger,
) -> None:
    """
    Test configuration and log warnings if some settings are not configured correctly.
    """

    # We use warning level so that the message is not sent to matrix again
    if not bool(settings.MATRIX_TOKEN):
        hyperion_error_logger.warning(
            "Matrix handlers are not configured in the .env file",
        )
    else:
        if not bool(settings.MATRIX_LOG_ERROR_ROOM_ID):
            hyperion_error_logger.warning(
                "Matrix handler is disabled for the error room",
            )
        if not bool(settings.MATRIX_LOG_AMAP_ROOM_ID):
            hyperion_error_logger.warning(
                "Matrix handler is disabled for the AMAP room",
            )

    # Create folder for calendars if they don't already exists
    await Path("data/ics/").mkdir(parents=True, exist_ok=True)
    await Path("data/core/").mkdir(parents=True, exist_ok=True)
    await Path("data/campaigns/").mkdir(parents=True, exist_ok=True)


async def init_lifespan(
    app: FastAPI,
    settings: Settings,
    hyperion_error_logger: logging.Logger,
    tracer_provider: TracerProvider | None,
    drop_db: bool,
) -> LifespanState:
    hyperion_error_logger.info("Startup: Initializing application")

    # We get `init_state` as a dependency, as tests
    # should override it to provide their own state
    await app.dependency_overrides.get(
        init_state,
        init_state,
    )(
        app=app,
        settings=settings,
        hyperion_error_logger=hyperion_error_logger,
        tracer_provider=tracer_provider,
    )

    redis_client: Redis | None = app.dependency_overrides.get(
        get_redis_client,
        get_redis_client,
    )()  # ty: ignore[unsound-assignment]

    number_of_workers = initialization.get_number_of_workers()
    if number_of_workers > 1:
        hyperion_error_logger.warning(
            "Multiple workers and no Redis client is configured: using fallback lock instead for app init",
        )

    # We need to run the database initialization only once across all the workers
    await initialization.use_lock_for_workers(
        init_db,
        "init_db",
        redis_client,
        number_of_workers,
        hyperion_error_logger,
        unlock_key="db_initialized",
        settings=settings,
        hyperion_error_logger=hyperion_error_logger,
        drop_db=drop_db,
    )

    # We need to test the configuration only once across all the workers
    await initialization.use_lock_for_workers(
        test_configuration,
        "test_configuration",
        redis_client,
        number_of_workers,
        hyperion_error_logger,
        settings=settings,
        hyperion_error_logger=hyperion_error_logger,
    )

    get_db_dependency: Callable[
        [],
        AsyncGenerator[AsyncSession],
    ] = app.dependency_overrides.get(
        get_db,
        get_db,
    )
    # We need to run the factories only once across all the workers
    async for db in get_db_dependency():
        await initialization.use_lock_for_workers(
            run_factories,
            "run_factories",
            redis_client,
            number_of_workers,
            hyperion_error_logger,
            db=db,
            settings=settings,
            hyperion_error_logger=hyperion_error_logger,
        )
    async for db in get_db_dependency():
        # We only need to initiate the Google API once across all the workers
        await initialization.use_lock_for_workers(
            init_google_API,
            "init_google_API",
            redis_client,
            number_of_workers,
            hyperion_error_logger,
            db=db,
            settings=settings,
        )

    async for db in get_db_dependency():
        notification_manager = app.dependency_overrides.get(
            get_notification_manager,
            get_notification_manager,
        )()
        # We only need to initialize the topics once across all the workers
        await initialization.use_lock_for_workers(
            initialize_notification_topics,
            "initialize_notification_topics",
            redis_client,
            number_of_workers,
            hyperion_error_logger,
            db=db,
            hyperion_error_logger=hyperion_error_logger,
            notification_manager=notification_manager,
        )

    return LifespanState()


# We wrap the application in a function to be able to pass the settings and drop_db parameters
# The drop_db parameter is used to drop the database tables before creating them again
def get_application(settings: Settings, drop_db: bool = False) -> FastAPI:
    # Initialize loggers
    LogConfig().initialize_loggers(settings=settings)

    hyperion_access_logger = logging.getLogger("hyperion.access")
    hyperion_security_logger = logging.getLogger("hyperion.security")
    hyperion_error_logger = logging.getLogger("hyperion.error")

    # Create telemetry providers before FastAPI initialization
    tracer_provider, meter_provider = configure_telemetry(settings.PROFILING_SETTINGS)
    telemetry_config: TelemetryConfig = {
        "tracer_provider": tracer_provider,
        "meter_provider": meter_provider,
    }

    # Creating a lifespan which will be called when the application starts then shuts down
    # https://fastapi.tiangolo.com/advanced/events/
    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncGenerator[LifespanState]:
        state = await init_lifespan(
            app=app,
            settings=settings,
            hyperion_error_logger=hyperion_error_logger,
            tracer_provider=tracer_provider,
            drop_db=drop_db,
        )

        yield state

        hyperion_error_logger.info("Shutting down")
        # We try disconnect gracefully as many resources as possible before shutting down
        try:
            await app.dependency_overrides.get(
                disconnect_state,
                disconnect_state,
            )(
                hyperion_error_logger=hyperion_error_logger,
            )
        finally:
            if tracer_provider is not None:
                await asyncio.to_thread(tracer_provider.shutdown)

            if meter_provider is not None:
                await asyncio.to_thread(meter_provider.shutdown)

    # Initialize app
    app = FastAPI(
        title="Hyperion",
        version=settings.HYPERION_VERSION,
        lifespan=lifespan,
        generate_unique_id_function=use_route_path_as_operation_id,
        telemetry=telemetry_config,
    )
    app.include_router(api.api_router)

    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.CORS_ORIGINS,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    calypsso = get_calypsso_app()
    app.mount("/calypsso", calypsso, "Calypsso")

    get_redis_client_dependency = app.dependency_overrides.get(
        get_redis_client,
        get_redis_client,
    )

    @app.middleware("http")
    async def logging_middleware(
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        """
        This middleware is called around each request.
        It logs the request and inject a unique identifier in the request that should be used to associate logs saved during the request.
        """
        # We use a middleware to log every request
        # See https://fastapi.tiangolo.com/tutorial/middleware/

        # We generate a unique identifier for the request and save it as a state.
        # This identifier will allow combining logs associated with the same request
        # https://www.starlette.io/requests/#other-state
        request_id = str(uuid.uuid4())
        request.state.request_id = request_id

        # This should never happen, but we log it just in case
        if request.client is None:
            hyperion_security_logger.warning(
                "Client information not available",
                extra={"path": request.url.path},
            )
            raise HTTPException(status_code=400, detail="No client information")

        ip_address = str(
            request.client.host,
        )  # host can be an Object of type IPv4Address or IPv6Address and would be refused by redis
        port = request.client.port

        redis_client: Redis | None = get_redis_client_dependency()  # ty: ignore[unsound-assignment]

        # We test the ip address with the redis limiter
        process = True
        if redis_client and settings.ENABLE_RATE_LIMITER:  # If redis is configured
            process, log = await limiter(
                redis_client,
                ip_address,
                settings.REDIS_LIMIT,
                settings.REDIS_WINDOW,
            )
            if log:
                hyperion_security_logger.warning(
                    "Rate limit reached",
                    extra={
                        "ip": ip_address,
                        "limit": settings.REDIS_LIMIT,
                        "window": settings.REDIS_WINDOW,
                    },
                )
        if process:
            start_time = time.perf_counter()
            response = await call_next(request)
            duration_ms = round((time.perf_counter() - start_time) * 1000, 2)

            hyperion_access_logger.info(
                "request",
                extra=RequestData(
                    ip=ip_address,
                    port=port,
                    method=request.method,
                    path=request.url.path,
                    status_code=response.status_code,
                    duration_ms=duration_ms,
                    request_id=request_id,
                ).model_dump(mode="json"),
            )
        else:
            response = Response(status_code=429, content="Too Many Requests")
            hyperion_access_logger.info(
                "request",
                extra=RequestData(
                    ip=ip_address,
                    port=port,
                    method=request.method,
                    path=request.url.path,
                    status_code=response.status_code,
                    duration_ms=0,
                    request_id=request_id,
                ).model_dump(mode="json"),
            )
        return response

    @app.exception_handler(RequestValidationError)
    async def validation_exception_handler(
        request: Request,
        exc: RequestValidationError,
    ):
        # We use a Debug logger to log the error as personal data may be present in the request
        hyperion_error_logger.debug(
            "Validation error",
            extra={
                "errors": exc.errors(),
                "request_id": request.state.request_id,
            },
        )

        return JSONResponse(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            content=jsonable_encoder({"detail": exc.errors(), "body": exc.body}),
        )

    @app.exception_handler(ContentHTTPException)
    async def auth_exception_handler(
        request: Request,
        exc: ContentHTTPException,
    ):
        return JSONResponse(
            status_code=exc.status_code,
            content=jsonable_encoder(exc.content),
            headers=exc.headers,
        )

    return app
