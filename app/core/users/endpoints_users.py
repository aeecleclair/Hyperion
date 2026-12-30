import logging
import uuid
from datetime import UTC, datetime, timedelta

import calypsso
from anyio import Path
from fastapi import (
    APIRouter,
    BackgroundTasks,
    Body,
    Depends,
    HTTPException,
    Query,
)
from fastapi.responses import FileResponse, RedirectResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import cruds_auth
from app.core.core_endpoints import cruds_core
from app.core.groups import cruds_groups, models_groups
from app.core.groups.groups_type import AccountType, GroupType
from app.core.notification.utils_notification import get_user_notification_topics
from app.core.schools.schools_type import SchoolType
from app.core.users import cruds_users, models_users, schemas_users
from app.core.users.factory_users import CoreUsersFactory
from app.core.users.tools_users import get_account_type_and_school_id_from_email
from app.core.utils import security
from app.core.utils.config import Settings
from app.dependencies import (
    get_db,
    get_mail_templates,
    get_notification_manager,
    get_request_id,
    get_settings,
    is_user,
    is_user_a_school_member,
    is_user_in,
    is_user_super_admin,
)
from app.types import standard_responses
from app.types.content_type import ContentType
from app.types.exceptions import (
    ObjectExpectedInDbNotFoundError,
    UserWithEmailAlreadyExistError,
)
from app.types.module import CoreModule
from app.types.s3_access import S3Access
from app.types.upload import FILE_RESPONSE, UploadFile
from app.utils.communication.notifications import NotificationManager
from app.utils.mail.mailworker import send_email
from app.utils.tools import (
    compress_and_save_image_file,
    create_and_send_email_migration,
    get_file_from_data,
)

router = APIRouter(tags=["Users"])

core_module = CoreModule(
    root="users",
    tag="Users",
    router=router,
    factory=CoreUsersFactory(),
)

hyperion_error_logger = logging.getLogger("hyperion.error")
hyperion_security_logger = logging.getLogger("hyperion.security")
hyperion_s3_logger = logging.getLogger("hyperion.s3")

S3_USER_SUBFOLDER = "users"


@router.get(
    "/users",
    response_model=list[schemas_users.CoreUserSimple],
    status_code=200,
)
async def read_users(
    accountTypes: list[AccountType] = Query(default=[]),
    db: AsyncSession = Depends(get_db),
    user: models_users.CoreUser = Depends(is_user_in(GroupType.admin)),
):
    """
    Return all users from database as a list of `CoreUserSimple`

    **This endpoint is only usable by administrators**
    """
    accountTypes = accountTypes if len(accountTypes) != 0 else list(AccountType)

    return await cruds_users.get_users(db, included_account_types=accountTypes)


@router.get(
    "/users/count",
    response_model=int,
    status_code=200,
)
async def count_users(
    db: AsyncSession = Depends(get_db),
    user: models_users.CoreUser = Depends(is_user_in(GroupType.admin)),
):
    """
    Return the number of users in the database

    **This endpoint is only usable by administrators**
    """

    return await cruds_users.count_users(db)


@router.get(
    "/users/search",
    response_model=list[schemas_users.CoreUserSimple],
    status_code=200,
)
async def search_users(
    query: str,
    limit: int | None = Query(default=None, ge=1),
    includedAccountTypes: list[AccountType] = Query(default=[]),
    excludedAccountTypes: list[AccountType] = Query(default=[]),
    includedGroups: list[str] = Query(default=[]),
    excludedGroups: list[str] = Query(default=[]),
    db: AsyncSession = Depends(get_db),
    user: models_users.CoreUser = Depends(is_user_a_school_member),
):
    """
    Search for a user using Jaro_Winkler distance algorithm.
    The `query` will be compared against users name, firstname and nickname.
    Assume that `query` is the beginning of a name, so we can capitalize words to improve results.

    **The user must be authenticated to use this endpoint**
    """

    return await cruds_users.get_users_search(
        db,
        query=query,
        limit=limit,
        included_account_types=includedAccountTypes,
        excluded_account_types=excludedAccountTypes,
        included_groups=includedGroups,
        excluded_groups=excludedGroups,
    )


@router.get(
    "/users/account-types/",
    response_model=list[AccountType],
    status_code=200,
)
async def get_account_types(
    db: AsyncSession = Depends(get_db),
    user: models_users.CoreUser = Depends(is_user_in(GroupType.admin)),
):
    """
    Return all account types hardcoded in the system
    """

    return list(AccountType)


@router.get(
    "/users/me",
    response_model=schemas_users.CoreUser,
    status_code=200,
)
async def read_current_user(
    user: models_users.CoreUser = Depends(is_user()),
):
    """
    Return `CoreUser` representation of current user

    **The user must be authenticated to use this endpoint**
    """

    return user


@router.post(
    "/users/create",
    response_model=standard_responses.Result,
    status_code=201,
)
async def create_user_by_user(
    user_create: schemas_users.CoreUserCreateRequest,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
    request_id: str = Depends(get_request_id),
    mail_templates: calypsso.MailTemplates = Depends(get_mail_templates),
):
    """
    Start the user account creation process. The user will be sent an email with a link to activate his account.
    > The received token needs to be sent to the `/users/activate` endpoint to activate the account.

    If the **password** is not provided, it will be required during the activation process. Don't submit a password if you are creating an account for someone else.

    When creating **student** or **staff** account a valid ECL email is required.
    Only admin users can create other **account types**, contact ÉCLAIR for more information.
    """

    # Make sure a confirmed account does not already exist
    db_user = await cruds_users.get_user_by_email(db=db, email=user_create.email)
    if db_user is not None:
        hyperion_security_logger.warning(
            "Create_user: an user with this email already exists",
            extra={
                "email": user_create.email,
                "request_id": request_id,
            },
        )
        # We will send to the email a message explaining they already have an account and can reset their password if they want.
        if settings.SMTP_ACTIVE:
            mail = mail_templates.get_mail_account_exist()
            background_tasks.add_task(
                send_email,
                recipient=user_create.email,
                subject=f"{settings.school.application_name} - your account already exists",
                content=mail,
                settings=settings,
            )

        # Fail silently: the user should not be informed that a user with the email address already exist.
        return standard_responses.Result(success=True)

    default_group_id: str | None = None
    nb_user = await cruds_users.count_users(db=db)
    nb_activation_tokens = await cruds_users.count_activation_tokens(db=db)
    if not settings.ALLOW_SELF_REGISTRATION and nb_user + nb_activation_tokens > 0:
        # If self registration is disabled, we want to check if the user was invited
        db_invitation = await cruds_users.get_user_invitation_by_email(
            email=user_create.email,
            db=db,
        )

        if db_invitation is None:
            # If the user was not invited, we can not create a new account
            hyperion_security_logger.warning(
                "Create_user: an user tried to create an account without being invited",
                extra={
                    "email": user_create.email,
                    "request_id": request_id,
                },
            )
            if settings.SMTP_ACTIVE:
                mail = mail_templates.get_mail_account_invitation_required()
                background_tasks.add_task(
                    send_email,
                    recipient=user_create.email,
                    subject=f"{settings.school.application_name} - you need an invitation to create an account",
                    content=mail,
                    settings=settings,
                )

            # Fail silently: the user should not be informed if this email was invited
            return standard_responses.Result(success=True)

        default_group_id = db_invitation.default_group_id

    # There might be an unconfirmed user in the database but its not an issue. We will generate a second activation token.

    await create_user(
        email=user_create.email,
        default_group_id=default_group_id,
        background_tasks=background_tasks,
        db=db,
        settings=settings,
        request_id=request_id,
        mail_templates=mail_templates,
    )

    return standard_responses.Result(success=True)


@router.post(
    "/users/batch-creation",
    response_model=standard_responses.BatchResult,
    status_code=201,
)
async def batch_create_users(
    user_creates: list[schemas_users.CoreBatchUserCreateRequest],
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
    request_id: str = Depends(get_request_id),
    mail_templates: calypsso.MailTemplates = Depends(get_mail_templates),
    user: models_users.CoreUser = Depends(is_user_in(GroupType.admin)),
):
    """
    Batch user account creation process. All users will be sent an email with a link to activate their account.
    > The received token needs to be send to `/users/activate` endpoint to activate the account.

    Even for creating **student** or **staff** account a valid ECL email is not required but should preferably be used.

    The endpoint return a dictionary of unsuccessful user creation: `{email: error message}`.

    NOTE: the activation link will only be valid for a limited time. You should probably use `/users/batch-invitation` endpoint instead, which will send an invitation email to the user.

    **This endpoint is only usable by administrators**
    """

    failed = {}

    for user_create in user_creates:
        try:
            await create_user(
                email=user_create.email,
                background_tasks=background_tasks,
                db=db,
                settings=settings,
                request_id=request_id,
                mail_templates=mail_templates,
                default_group_id=user_create.default_group_id,
            )
        except Exception as error:
            failed[user_create.email] = str(error)

    return standard_responses.BatchResult(failed=failed)


@router.post(
    "/users/batch-invitation",
    response_model=standard_responses.BatchResult,
    status_code=201,
)
async def batch_invite_users(
    user_invites: list[schemas_users.CoreBatchUserCreateRequest],
    db: AsyncSession = Depends(get_db),
    mail_templates: calypsso.MailTemplates = Depends(get_mail_templates),
    user: models_users.CoreUser = Depends(is_user_in(GroupType.admin)),
    settings: Settings = Depends(get_settings),
):
    """
    Batch user account invitation process. All users will be sent an email encouraging them to create an account.
    These emails will be whitelisted in Hyperion. If self registration is disabled only whitelisted emails will be able to create an account.

    The endpoint return a dictionary of unsuccessful user creation: `{email: error message}`.

    **This endpoint is only usable by administrators**
    """

    failed = {}

    already_invited_emails = await cruds_users.get_user_invitation_by_emails(
        db=db,
        emails=[user_invite.email for user_invite in user_invites],
    )

    for user_invite in user_invites:
        try:
            if user_invite.email not in already_invited_emails:
                # If the user was already invited, we only send them an email
                await cruds_users.create_invitation(
                    email=user_invite.email,
                    default_group_id=user_invite.default_group_id,
                    db=db,
                )

            creation_url = settings.CLIENT_URL + calypsso.get_register_relative_url(
                external=True,
                email=user_invite.email,
            )

            await cruds_core.add_queued_email(
                email=user_invite.email,
                subject=f"{settings.school.application_name} - you have been invited to create an account",
                body=mail_templates.get_mail_account_invitation(
                    creation_url=creation_url,
                ),
                db=db,
            )
        except Exception as error:
            # Maybe we should not log exception due to malformed email address
            hyperion_error_logger.exception(
                "Batch_invite_users: could not send email invitation",
                extra={
                    "email": user_invite.email,
                    "request_id": str(uuid.uuid4()),
                },
            )
            failed[user_invite.email] = str(error)

    return standard_responses.BatchResult(failed=failed)


async def create_user(
    email: str,
    default_group_id: str | None,
    background_tasks: BackgroundTasks,
    db: AsyncSession,
    settings: Settings,
    request_id: str,
    mail_templates: calypsso.MailTemplates,
) -> None:
    """
    User creation process. This function is used by both `/users/create` and `/users/admin/create` endpoints
    """
    # Warning: the validation token (and thus user_unconfirmed object) should **never** be returned in the request

    # If an account already exist, we can not create a new one
    db_user = await cruds_users.get_user_by_email(db=db, email=email)
    if db_user is not None:
        raise UserWithEmailAlreadyExistError(email)
    # There might be an unconfirmed user in the database but its not an issue. We will generate a second activation token.

    activation_token = security.generate_token(nbytes=16)

    # Add the unconfirmed user to the unconfirmed_user table

    user_unconfirmed = models_users.CoreUserUnconfirmed(
        id=str(uuid.uuid4()),
        email=email,
        activation_token=activation_token,
        created_on=datetime.now(UTC),
        expire_on=datetime.now(UTC)
        + timedelta(hours=settings.USER_ACTIVATION_TOKEN_EXPIRE_HOURS),
        default_group_id=default_group_id,
    )

    await cruds_users.create_unconfirmed_user(user_unconfirmed=user_unconfirmed, db=db)

    # After adding the unconfirmed user to the database, we got an activation token that need to be send by email,
    # in order to make sure the email address is valid

    account_type, _ = await get_account_type_and_school_id_from_email(
        email=email,
        db=db,
        settings=settings,
    )

    calypsso_activate_url = settings.CLIENT_URL + calypsso.get_activate_relative_url(
        activation_token=activation_token,
        external=(
            account_type != AccountType.student
        ),  # External users are not asked for ECL specific information
    )

    if settings.SMTP_ACTIVE:
        mail = mail_templates.get_mail_account_activation(
            calypsso_activate_url,
        )

        background_tasks.add_task(
            send_email,
            recipient=email,
            subject=f"{settings.school.application_name} - confirm your email",
            content=mail,
            settings=settings,
        )
        hyperion_security_logger.info(
            "Create_user: Creating an unconfirmed account",
            extra={
                "email": email,
                "request_id": request_id,
            },
            # f"Create_user: Creating an unconfirmed account for {email} ({request_id})",
        )
    else:
        hyperion_security_logger.info(
            "Create_user: Creating an unconfirmed account",
            extra={
                "email": email,
                "calypsso_activate_url": calypsso_activate_url,
                "request_id": request_id,
            },
        )


@router.post(
    "/users/activate",
    response_model=standard_responses.Result,
    status_code=201,
)
async def activate_user(
    user: schemas_users.CoreUserActivateRequest,
    db: AsyncSession = Depends(get_db),
    request_id: str = Depends(get_request_id),
    settings: Settings = Depends(get_settings),
    notification_manager: NotificationManager = Depends(get_notification_manager),
):
    """
    Activate the previously created account.

    **token**: the activation token sent by email to the user

    **password**: user password, required if it was not provided previously
    """
    # We need to find the corresponding user_unconfirmed
    unconfirmed_user = await cruds_users.get_unconfirmed_user_by_activation_token(
        db=db,
        activation_token=user.activation_token,
    )
    if unconfirmed_user is None:
        raise HTTPException(status_code=404, detail="Invalid activation token")

    # We need to make sure the unconfirmed user is still valid
    if unconfirmed_user.expire_on < datetime.now(UTC):
        return RedirectResponse(
            url=settings.CLIENT_URL
            + calypsso.get_message_relative_url(
                message_type=calypsso.TypeMessage.token_expired,
            ),
        )

    # An account with the same email may exist if:
    # - the user called two times the user creation endpoints and got two activation token
    # - used a first token to activate its account
    # - tries to use the second one
    # Though usually all activation tokens linked to the email should have been deleted when the account was activated
    db_user = await cruds_users.get_user_by_email(db=db, email=unconfirmed_user.email)
    if db_user is not None:
        raise HTTPException(
            status_code=400,
            detail=f"The account with the email {unconfirmed_user.email} is already confirmed",
        )

    # Get the account type and school_id from the email
    account_type, school_id = await get_account_type_and_school_id_from_email(
        email=unconfirmed_user.email,
        db=db,
        settings=settings,
    )
    # A password should have been provided
    password_hash = security.get_password_hash(user.password)

    nb_user = await cruds_users.count_users(db=db)
    is_super_admin = False
    if nb_user == 0:
        is_super_admin = True
        unconfirmed_user.default_group_id = GroupType.admin.value

    confirmed_user = models_users.CoreUser(
        id=unconfirmed_user.id,
        email=unconfirmed_user.email,
        school_id=school_id,
        account_type=account_type,
        password_hash=password_hash,
        name=user.name,
        firstname=user.firstname,
        nickname=user.nickname,
        birthday=user.birthday,
        promo=user.promo,
        phone=user.phone,
        floor=user.floor,
        created_on=datetime.now(UTC),
        is_super_admin=is_super_admin,
    )
    # We add the new user to the database
    await cruds_users.create_user(db=db, user=confirmed_user)

    # We remove all unconfirmed users with the same email address
    await cruds_users.delete_unconfirmed_user_by_email(
        db=db,
        email=unconfirmed_user.email,
    )

    await db.flush()

    if bool(unconfirmed_user.default_group_id):
        # If the user was invited, we add him to the group he was invited to
        await cruds_groups.create_membership(
            db=db,
            membership=models_groups.CoreMembership(
                user_id=confirmed_user.id,
                group_id=unconfirmed_user.default_group_id,
                description=None,
            ),
        )

    hyperion_security_logger.info(
        "Activate_user: Activated user",
        extra={
            "user_id": confirmed_user.id,
            "user_email": confirmed_user.email,
            "request_id": request_id,
        },
    )
    # We need to create a file for the user in S3
    # It will only contain the user email address as it is all we need to identify the person
    hyperion_s3_logger.info(
        confirmed_user.email,
        extra={"s3_filename": confirmed_user.id, "s3_subfolder": S3_USER_SUBFOLDER},
    )

    # We fetch the user again to load its groups, including the membership created above
    db_user = await cruds_users.get_user_by_id(db=db, user_id=confirmed_user.id)
    if db_user is None:
        raise ObjectExpectedInDbNotFoundError(
            object_name="CoreUser",
            object_id=confirmed_user.id,
        )

    # We want to subscribe the user to all topics by default
    topics = await get_user_notification_topics(user=db_user, db=db)
    for topic in topics:
        await notification_manager.subscribe_user_to_topic(
            topic_id=topic.id,
            user_id=db_user.id,
            db=db,
        )

    return standard_responses.Result()


@router.post(
    "/users/s3-init",
    status_code=204,
)
async def init_s3_for_users(
    db: AsyncSession = Depends(get_db),
    _: models_users.CoreUser = Depends(is_user_in(GroupType.admin)),
    settings: Settings = Depends(get_settings),
):
    """
    This endpoint is used to initialize the S3 bucket for users.
    It will create a file for each existing user in the S3 bucket.
    It should be used only once, when the S3 bucket is created.
    """

    # Get all users
    users = await cruds_users.get_users(db=db)

    # Get all files in the S3 bucket
    # We need to use the S3Access class to get the files in the bucket
    s3_access = S3Access(
        failure_logger="hyperion.error",
        folder="users"
        if settings.S3_DIRECTORY is None
        else settings.S3_DIRECTORY + "/users",
        s3_bucket_name=settings.S3_BUCKET_NAME,
        s3_access_key_id=settings.S3_ACCESS_KEY_ID,
        s3_secret_access_key=settings.S3_SECRET_ACCESS_KEY,
    )
    stored_files = await s3_access.list_object("")
    file_names = [obj["Key"].split("/")[-1] for obj in stored_files["Contents"]]
    count = 0
    for user in users:
        if user.id not in file_names:
            # Create a file for each user
            s3_access.write_file(
                message=user.email,
                filename=user.id,
            )
            count += 1
    hyperion_error_logger.info(
        f"Created {count} files in S3 bucket for users",
    )


@router.post(
    "/users/recover",
    response_model=standard_responses.Result,
    status_code=201,
)
async def recover_user(
    # We use embed for email parameter: https://fastapi.tiangolo.com/tutorial/body-multiple-params/#embed-a-single-body-parameter
    email: str = Body(..., embed=True),
    db: AsyncSession = Depends(get_db),
    mail_templates: calypsso.MailTemplates = Depends(get_mail_templates),
    settings: Settings = Depends(get_settings),
):
    """
    Allow a user to start a password reset process.

    If the provided **email** corresponds to an existing account, a password reset token will be sent.
    Using this token, the password can be changed with `/users/reset-password` endpoint
    """

    db_user = await cruds_users.get_user_by_email(db=db, email=email)
    if db_user is None:
        if settings.SMTP_ACTIVE:
            calypsso_register_url = (
                settings.CLIENT_URL
                + calypsso.get_register_relative_url(
                    external=True,
                )
            )

            mail = mail_templates.get_mail_reset_password_account_does_not_exist(
                register_url=calypsso_register_url,
            )
            send_email(
                recipient=email,
                subject=f"{settings.school.application_name} - reset your password",
                content=mail,
                settings=settings,
            )
        else:
            hyperion_security_logger.info(
                "Reset password failed: user does not exist",
                extra={
                    "email": email,
                },
            )

    else:
        # The user exists, we can send a password reset invitation
        reset_token = security.generate_token()

        recover_request = models_users.CoreUserRecoverRequest(
            email=email,
            user_id=db_user.id,
            reset_token=reset_token,
            created_on=datetime.now(UTC),
            expire_on=datetime.now(UTC)
            + timedelta(hours=settings.PASSWORD_RESET_TOKEN_EXPIRE_HOURS),
        )

        await cruds_users.create_user_recover_request(
            db=db,
            recover_request=recover_request,
        )

        calypsso_reset_url = (
            settings.CLIENT_URL
            + calypsso.get_reset_password_relative_url(reset_token=reset_token)
        )

        if settings.SMTP_ACTIVE:
            mail = mail_templates.get_mail_reset_password(
                confirmation_url=calypsso_reset_url,
            )
            send_email(
                recipient=db_user.email,
                subject=f"{settings.school.application_name} - reset your password",
                content=mail,
                settings=settings,
            )
        else:
            hyperion_security_logger.info(
                f"Reset password for {email}: {calypsso_reset_url}",
            )

    return standard_responses.Result()


@router.post(
    "/users/reset-password",
    response_model=standard_responses.Result,
    status_code=201,
)
async def reset_password(
    reset_password_request: schemas_users.ResetPasswordRequest,
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
):
    """
    Reset the user password, using a **reset_token** provided by `/users/recover` endpoint.
    """
    recover_request = await cruds_users.get_recover_request_by_reset_token(
        db=db,
        reset_token=reset_password_request.reset_token,
    )
    if recover_request is None:
        raise HTTPException(status_code=404, detail="Invalid reset token")

    # We need to make sure the unconfirmed user is still valid
    if recover_request.expire_on < datetime.now(UTC):
        return RedirectResponse(
            url=settings.CLIENT_URL
            + calypsso.get_message_relative_url(
                message_type=calypsso.TypeMessage.token_expired,
            ),
        )

    new_password_hash = security.get_password_hash(reset_password_request.new_password)
    await cruds_users.update_user_password_by_id(
        db=db,
        user_id=recover_request.user_id,
        new_password_hash=new_password_hash,
    )

    # As the user has reset its password, all other recovery requests can be deleted from the table
    await cruds_users.delete_recover_request_by_email(
        db=db,
        email=recover_request.email,
    )

    # Revoke existing auth refresh tokens
    # to force the user to reauthenticate on all services and devices
    # when their token expire
    await cruds_auth.revoke_refresh_token_by_user_id(
        db=db,
        user_id=recover_request.user_id,
        reason="Password reset",
    )

    return standard_responses.Result()


@router.post(
    "/users/migrate-mail",
    status_code=204,
)
async def migrate_mail(
    mail_migration: schemas_users.MailMigrationRequest,
    db: AsyncSession = Depends(get_db),
    user: models_users.CoreUser = Depends(is_user()),
    mail_templates: calypsso.MailTemplates = Depends(get_mail_templates),
    settings: Settings = Depends(get_settings),
):
    """
    This endpoint will send a confirmation code to the user's new email address. He will need to use this code to confirm the change with `/users/confirm-mail-migration` endpoint.
    """

    existing_user = await cruds_users.get_user_by_email(
        db=db,
        email=mail_migration.new_email,
    )
    if existing_user is not None:
        hyperion_security_logger.info(
            "Email migration: There is already an account with this email",
            extra={
                "new_email": mail_migration.new_email,
                "user_id": user.id,
            },
        )
        if settings.SMTP_ACTIVE:
            mail = mail_templates.get_mail_mail_migration_already_exist()
            send_email(
                recipient=mail_migration.new_email,
                subject=f"{settings.school.application_name} - Confirm your new email address",
                content=mail,
                settings=settings,
            )
        return

    # We need to make sur the user will keep the same school if he is not a no_school user
    _, new_school_id = await get_account_type_and_school_id_from_email(
        email=mail_migration.new_email,
        db=db,
        settings=settings,
    )
    if user.school_id not in (SchoolType.no_school.value, new_school_id):
        raise HTTPException(
            status_code=400,
            detail="New email address is not compatible with the current school",
        )

    await create_and_send_email_migration(
        user_id=user.id,
        new_email=mail_migration.new_email,
        old_email=user.email,
        db=db,
        mail_templates=mail_templates,
        settings=settings,
        make_user_external=False,
    )


@router.get(
    "/users/migrate-mail-confirm",
    response_model=str,
    status_code=200,
)
async def migrate_mail_confirm(
    token: str,
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
):
    """
    This endpoint will updates the user new email address.
    The user will need to use the confirmation code sent by the `/users/migrate-mail` endpoint.
    """

    migration_object = await cruds_users.get_email_migration_code_by_token(
        confirmation_token=token,
        db=db,
    )

    if migration_object is None:
        raise HTTPException(
            status_code=404,
            detail="Invalid confirmation token for this user",
        )

    existing_user = await cruds_users.get_user_by_email(
        db=db,
        email=migration_object.new_email,
    )
    if existing_user is not None:
        hyperion_security_logger.info(
            "Email migration: There is already an account with this email",
            extra={
                "new_email": migration_object.new_email,
                "user_id": migration_object.user_id,
            },
        )
        raise HTTPException(
            status_code=400,
            detail=f"There is already an account with the email {migration_object.new_email}",
        )

    user = await cruds_users.get_user_by_id(
        db=db,
        user_id=migration_object.user_id,
    )
    if user is None:
        raise HTTPException(
            status_code=404,
            detail="User not found",
        )

    account, new_school_id = await get_account_type_and_school_id_from_email(
        email=migration_object.new_email,
        db=db,
        settings=settings,
    )

    await cruds_users.update_user(
        db=db,
        user_id=migration_object.user_id,
        user_update=schemas_users.CoreUserUpdateAdmin(
            email=migration_object.new_email,
            account_type=account,
            school_id=new_school_id,
        ),
    )

    await db.flush()

    await cruds_users.delete_email_migration_code_by_token(
        confirmation_token=token,
        db=db,
    )

    path = Path("data/core/mail-migration-archives.txt")
    async with await path.open(
        mode="a",
    ) as file:
        await file.write(
            f"{migration_object.user_id},{migration_object.old_email},{migration_object.new_email}\n",
        )

    return "The email address has been successfully updated"


@router.post(
    "/users/change-password",
    response_model=standard_responses.Result,
    status_code=201,
)
async def change_password(
    change_password_request: schemas_users.ChangePasswordRequest,
    db: AsyncSession = Depends(get_db),
):
    """
    Change a user password.

    This endpoint will check the **old_password**, see also the `/users/reset-password` endpoint if the user forgot their password.
    """

    user = await security.authenticate_user(
        db=db,
        email=change_password_request.email,
        password=change_password_request.old_password,
    )
    if user is None:
        raise HTTPException(status_code=403, detail="The old password is invalid")

    new_password_hash = security.get_password_hash(change_password_request.new_password)
    await cruds_users.update_user_password_by_id(
        db=db,
        user_id=user.id,
        new_password_hash=new_password_hash,
    )

    # Revoke existing auth refresh tokens
    # to force the user to reauthenticate on all services and devices
    # when their token expire
    await cruds_auth.revoke_refresh_token_by_user_id(
        db=db,
        user_id=user.id,
        reason="Password changed",
    )

    return standard_responses.Result()


# We put the following endpoints at the end of the file to prevent them
# from interacting with the previous endpoints
# Ex: /users/activate is interpreted as a user whose id is "activate"


@router.get(
    "/users/{user_id}",
    response_model=schemas_users.CoreUser,
    status_code=200,
)
async def read_user(
    user_id: str,
    db: AsyncSession = Depends(get_db),
    user: models_users.CoreUser = Depends(is_user_in(GroupType.admin)),
):
    """
    Return `CoreUser` representation of user with id `user_id`

    **The user must be authenticated to use this endpoint**
    """

    db_user = await cruds_users.get_user_by_id(db=db, user_id=user_id)
    if db_user is None:
        raise HTTPException(status_code=404, detail="User not found")
    return db_user


# TODO: readd this after making sure all information about the user has been deleted
# @router.delete(
#    "/users/{user_id}",
#    status_code=204,
## )
# async def delete_user(user_id: str, db: AsyncSession = Depends(get_db), user: models_users.CoreUser = Depends(is_user_in(GroupType.admin))):
#    """Delete user from database by id"""
#    # TODO: WARNING - deleting an user without removing its relations ship in other tables will have unexpected consequences
#
#    await cruds_users.delete_user(db=db, user_id=user_id)


@router.post(
    "/users/me/ask-deletion",
    status_code=204,
)
async def delete_user(
    user: models_users.CoreUser = Depends(is_user()),
):
    """
    This endpoint will ask administrators to process to the user deletion.
    This manual verification is needed to prevent data from being deleting for other users
    """
    hyperion_security_logger.info(
        "User has requested to delete their account.",
        extra={
            "user_id": user.id,
            "user_email": user.email,
        },
    )


@router.patch(
    "/users/me",
    status_code=204,
)
async def update_current_user(
    user_update: schemas_users.CoreUserUpdate,
    db: AsyncSession = Depends(get_db),
    user: models_users.CoreUser = Depends(is_user()),
):
    """
    Update the current user, the request should contain a JSON with the fields to change (not necessarily all fields) and their new value

    **The user must be authenticated to use this endpoint**
    """

    await cruds_users.update_user(db=db, user_id=user.id, user_update=user_update)


@router.post(
    "/users/merge",
    status_code=204,
)
async def merge_users(
    user_fusion: schemas_users.CoreUserFusionRequest,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
    user: models_users.CoreUser = Depends(is_user_in(GroupType.admin)),
    settings: Settings = Depends(get_settings),
    mail_templates: calypsso.MailTemplates = Depends(get_mail_templates),
):
    """
    Fusion two users into one. The first user will be deleted and its data will be transferred to the second user.
    """
    hyperion_security_logger.info(
        "Admin has requested to merge two accounts",
        extra={
            "admin_id": user.id,
            "admin_email": user.email,
            "user_kept_email": user_fusion.user_kept_email,
            "user_deleted_email": user_fusion.user_deleted_email,
        },
    )
    user_kept = await cruds_users.get_user_by_email(
        db=db,
        email=user_fusion.user_kept_email,
    )
    if user_kept is None:
        raise HTTPException(status_code=404, detail="User kept not found")

    user_deleted = await cruds_users.get_user_by_email(
        db=db,
        email=user_fusion.user_deleted_email,
    )
    if user_deleted is None:
        raise HTTPException(status_code=404, detail="User deleted not found")

    await cruds_users.fusion_users(
        db=db,
        user_kept_id=user_kept.id,
        user_deleted_id=user_deleted.id,
    )

    mail = mail_templates.get_mail_account_merged(
        deleted_mail=user_deleted.email,
        kept_mail=user_kept.email,
    )

    if settings.SMTP_ACTIVE:
        background_tasks.add_task(
            send_email,
            recipient=[user_kept.email, user_deleted.email],
            subject=f"{settings.school.application_name} - Accounts merged",
            content=mail,
            settings=settings,
        )
    hyperion_security_logger.info(
        "Admin has merged two accounts",
        extra={
            "admin_id": user.id,
            "admin_email": user.email,
            "user_kept_email": user_kept.email,
            "user_deleted_email": user_deleted.email,
        },
    )


@router.patch(
    "/users/{user_id}",
    status_code=204,
)
async def update_user(
    user_id: str,
    user_update: schemas_users.CoreUserUpdateAdmin,
    db: AsyncSession = Depends(get_db),
    user: models_users.CoreUser = Depends(is_user_in(GroupType.admin)),
):
    """
    Update an user, the request should contain a JSON with the fields to change (not necessarily all fields) and their new value

    **This endpoint is only usable by administrators**
    """
    db_user = await cruds_users.get_user_by_id(db=db, user_id=user_id)
    if not db_user:
        raise HTTPException(status_code=404, detail="User not found")

    await cruds_users.update_user(db=db, user_id=user_id, user_update=user_update)


@router.patch(
    "/users/{user_id}/super-admin",
    status_code=204,
)
async def update_user_as_super_admin(
    user_id: str,
    db: AsyncSession = Depends(get_db),
    user: models_users.CoreUser = Depends(is_user_super_admin),
):
    """
    Update an user, the request should contain a JSON with the fields to change (not necessarily all fields) and their new value

    **This endpoint is only usable by administrators**
    """
    db_user = await cruds_users.get_user_by_id(db=db, user_id=user_id)
    if not db_user:
        raise HTTPException(status_code=404, detail="User not found")

    await cruds_users.update_user_as_super_admin(db=db, user_id=user_id)


@router.post(
    "/users/me/profile-picture",
    response_model=standard_responses.Result,
    status_code=201,
)
async def create_current_user_profile_picture(
    image: UploadFile,
    user: models_users.CoreUser = Depends(is_user()),
):
    """
    Upload a profile picture for the current user.

    **The user must be authenticated to use this endpoint**
    """

    await compress_and_save_image_file(
        upload_file=image,
        directory="profile-pictures",
        filename=user.id,
        accepted_content_types=[
            ContentType.jpg,
            ContentType.png,
            ContentType.webp,
        ],
        max_file_size=1024 * 1024 * 5,  # 5 MB
        height=300,
        width=300,
        quality=85,
    )

    return standard_responses.Result(success=True)


@router.get(
    "/users/me/profile-picture",
    response_class=FileResponse,
    responses=FILE_RESPONSE,
    status_code=200,
)
async def read_own_profile_picture(
    user: models_users.CoreUser = Depends(is_user()),
):
    """
    Get the profile picture of the authenticated user.
    """

    return await get_file_from_data(
        directory="profile-pictures",
        filename=str(user.id),
        default_asset="assets/images/default_profile_picture.png",
    )


@router.get(
    "/users/{user_id}/profile-picture",
    response_class=FileResponse,
    responses=FILE_RESPONSE,
    status_code=200,
)
async def read_user_profile_picture(
    user_id: str,
    db: AsyncSession = Depends(get_db),
):
    """
    Get the profile picture of an user.

    Unauthenticated users can use this endpoint (needed for some OIDC services)
    """

    db_user = await cruds_users.get_user_by_id(db=db, user_id=user_id)
    if not db_user:
        raise HTTPException(status_code=404, detail="User not found")

    return await get_file_from_data(
        directory="profile-pictures",
        filename=str(user_id),
        default_asset="assets/images/default_profile_picture.png",
    )
