"""
File defining the API itself, using fastAPI and schemas, and calling the cruds functions

Group management is part of the core of Hyperion. These endpoints allow managing membership between users and groups.
"""

import logging
import uuid

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import FileResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.groups import cruds_groups, models_groups, schemas_groups
from app.core.groups.factory_groups import CoreGroupsFactory
from app.core.groups.groups_type import GroupType
from app.core.notification.utils_notification import get_topics_restricted_to_group_id
from app.core.users import cruds_users, models_users
from app.dependencies import (
    get_db,
    get_notification_manager,
    get_request_id,
    is_user,
    is_user_in,
)
from app.types.content_type import ContentType
from app.types.module import CoreModule
from app.types.upload import FILE_RESPONSE, UploadFile
from app.utils.communication.notifications import NotificationManager
from app.utils.tools import (
    compress_and_save_image_file,
    get_file_from_data,
    is_user_member_of_any_group,
)

router = APIRouter(tags=["Groups"])

core_module = CoreModule(
    root="groups",
    tag="Groups",
    router=router,
    factory=CoreGroupsFactory(),
)

hyperion_security_logger = logging.getLogger("hyperion.security")


@router.get(
    "/groups/",
    response_model=list[schemas_groups.CoreGroupSimple],
    status_code=200,
)
async def read_groups(
    db: AsyncSession = Depends(get_db),
    user: models_users.CoreUser = Depends(is_user()),
):
    """
    Return all groups from database as a list of dictionaries
    """
    if not user.is_super_admin and not is_user_member_of_any_group(
        user=user,
        allowed_groups=[GroupType.admin],
    ):
        raise HTTPException(
            status_code=403,
            detail="You are not allowed to access this resource",
        )

    return await cruds_groups.get_groups(db)


@router.get(
    "/groups/{group_id}",
    response_model=schemas_groups.CoreGroup,
    status_code=200,
)
async def read_group(
    group_id: str,
    db: AsyncSession = Depends(get_db),
    user=Depends(is_user_in(GroupType.admin)),
):
    """
    Return group with id from database as a dictionary. This includes a list of users being members of the group.

    **This endpoint is only usable by administrators**
    """

    db_group = await cruds_groups.get_group_by_id(db=db, group_id=group_id)
    if db_group is None:
        raise HTTPException(status_code=404, detail="Group not found")
    return db_group


@router.post(
    "/groups/",
    response_model=schemas_groups.CoreGroupSimple,
    status_code=201,
)
async def create_group(
    group: schemas_groups.CoreGroupCreate,
    db: AsyncSession = Depends(get_db),
    user=Depends(is_user_in(GroupType.admin)),
):
    """
    Create a new group.

    **This endpoint is only usable by administrators**
    """
    if await cruds_groups.get_group_by_name(group_name=group.name, db=db) is not None:
        raise HTTPException(
            status_code=400,
            detail="A group with the name {group.name} already exist",
        )

    db_group = models_groups.CoreGroup(
        id=str(uuid.uuid4()),
        name=group.name,
        description=group.description,
    )
    return await cruds_groups.create_group(group=db_group, db=db)


@router.patch(
    "/groups/{group_id}",
    status_code=204,
)
async def update_group(
    group_id: str,
    group_update: schemas_groups.CoreGroupUpdate,
    db: AsyncSession = Depends(get_db),
    user=Depends(is_user_in(GroupType.admin)),
):
    """
    Update the name or the description of a group.

    **This endpoint is only usable by administrators**
    """
    group = await cruds_groups.get_group_by_id(db=db, group_id=group_id)

    if not group:
        raise HTTPException(status_code=404, detail="Group not found")

    # If the request ask to update the group name, we need to check it is available
    if bool(group_update.name) and group_update.name != group.name:
        if (
            await cruds_groups.get_group_by_name(group_name=group_update.name, db=db)
            is not None
        ):
            raise HTTPException(
                status_code=400,
                detail="A group with the name {group.name} already exist",
            )

    await cruds_groups.update_group(db=db, group_id=group_id, group_update=group_update)


@router.post(
    "/groups/membership",
    response_model=schemas_groups.CoreGroup,
    status_code=201,
)
async def create_membership(
    membership: schemas_groups.CoreMembership,
    db: AsyncSession = Depends(get_db),
    user: models_users.CoreUser = Depends(is_user_in(GroupType.admin)),
    request_id: str = Depends(get_request_id),
):
    """
    Create a new membership in database and return the group. This allows to "add a user to a group".

    **This endpoint is only usable by administrators**
    """

    # We need to check provided ids are valid
    # TODO: use tools function
    group_db = await cruds_groups.get_group_by_id(group_id=membership.group_id, db=db)
    if group_db is None:
        raise HTTPException(status_code=400, detail="Invalid group_id")
    user_db = await cruds_users.get_user_by_id(user_id=membership.user_id, db=db)
    if user_db is None:
        raise HTTPException(status_code=400, detail="Invalid user_id")

    hyperion_security_logger.warning(
        "Create_membership: Admin user added user to group",
        extra={
            "admin_id": user.id,
            "admin_email": user.email,
            "user_id": user_db.id,
            "user_email": user_db.email,
            "group_id": group_db.id,
            "group_name": group_db.name,
            "request_id": request_id,
        },
    )

    membership_db = models_groups.CoreMembership(
        user_id=membership.user_id,
        group_id=membership.group_id,
        description=membership.description,
    )
    return await cruds_groups.create_membership(db=db, membership=membership_db)


@router.post(
    "/groups/batch-membership",
    status_code=204,
)
async def create_batch_membership(
    batch_membership: schemas_groups.CoreBatchMembership,
    db: AsyncSession = Depends(get_db),
    user: models_users.CoreUser = Depends(is_user_in(GroupType.admin)),
    request_id: str = Depends(get_request_id),
):
    """
    Add a list of user to a group, using a list of email.
    If an user does not exist it will be ignored.

    **This endpoint is only usable by administrators**
    """

    group_db = await cruds_groups.get_group_by_id(
        group_id=batch_membership.group_id,
        db=db,
    )
    if group_db is None:
        raise HTTPException(status_code=400, detail="Invalid group_id")

    hyperion_security_logger.warning(
        "Create_batch_membership: Admin user added users to group in batch",
        extra={
            "admin_id": user.id,
            "admin_email": user.email,
            "group_id": group_db.id,
            "group_name": group_db.name,
            "user_emails": batch_membership.user_emails,
            "request_id": request_id,
        },
    )

    for email in batch_membership.user_emails:
        user_db = await cruds_users.get_user_by_email(db=db, email=email)

        # We only want to add existing users to the group
        if user_db is not None:
            membership_db = models_groups.CoreMembership(
                user_id=user_db.id,
                group_id=batch_membership.group_id,
                description=batch_membership.description,
            )
            try:
                await cruds_groups.create_membership(db=db, membership=membership_db)
            except ValueError:
                pass

        # If the user does not exist, we will pass silently


@router.delete(
    "/groups/membership",
    status_code=204,
)
async def delete_membership(
    membership: schemas_groups.CoreMembershipDelete,
    db: AsyncSession = Depends(get_db),
    user: models_users.CoreUser = Depends(is_user_in(GroupType.admin)),
    request_id: str = Depends(get_request_id),
    notification_manager: NotificationManager = Depends(get_notification_manager),
):
    """
    Delete a membership using the user and group ids.

    **This endpoint is only usable by administrators**
    """

    hyperion_security_logger.warning(
        "Delete_membership: Admin user removed user from group",
        extra={
            "admin_id": user.id,
            "admin_email": user.email,
            "user_id": membership.user_id,
            "group_id": membership.group_id,
            "request_id": request_id,
        },
    )

    # To remove a user from a group, we should unsubscribe this user from all
    # topic that required to be a member of this group
    restricted_topics = await get_topics_restricted_to_group_id(
        group_id=membership.group_id,
        db=db,
    )
    for topic in restricted_topics:
        await notification_manager.unsubscribe_user_to_topic(
            topic_id=topic.id,
            user_id=membership.user_id,
            db=db,
        )

    await cruds_groups.delete_membership_by_group_and_user_id(
        group_id=membership.group_id,
        user_id=membership.user_id,
        db=db,
    )


@router.delete(
    "/groups/batch-membership",
    status_code=204,
)
async def delete_batch_membership(
    batch_membership: schemas_groups.CoreBatchDeleteMembership,
    db: AsyncSession = Depends(get_db),
    user: models_users.CoreUser = Depends(is_user_in(GroupType.admin)),
    request_id: str = Depends(get_request_id),
    notification_manager: NotificationManager = Depends(get_notification_manager),
):
    """
    This endpoint removes all users from a given group.

    **This endpoint is only usable by administrators**
    """

    group_db = await cruds_groups.get_group_by_id(
        group_id=batch_membership.group_id,
        db=db,
    )
    if group_db is None:
        raise HTTPException(status_code=400, detail="Invalid group_id")

    # To remove a user from a group, we should unsubscribe this user from all
    # topic that required to be a member of this group
    restricted_topics = await get_topics_restricted_to_group_id(
        group_id=batch_membership.group_id,
        db=db,
    )
    for topic in restricted_topics:
        for user_from_group in group_db.members:
            await notification_manager.unsubscribe_user_to_topic(
                topic_id=topic.id,
                user_id=user_from_group.id,
                db=db,
            )

    hyperion_security_logger.warning(
        "Delete_batch_membership: Admin user removed all users from group in batch",
        extra={
            "admin_id": user.id,
            "admin_email": user.email,
            "group_id": group_db.id,
            "group_name": group_db.name,
            "request_id": request_id,
        },
    )

    await cruds_groups.delete_membership_by_group_id(
        group_id=batch_membership.group_id,
        db=db,
    )


@router.delete(
    "/groups/{group_id}",
    status_code=204,
)
async def delete_group(
    group_id: str,
    db: AsyncSession = Depends(get_db),
    user=Depends(is_user_in(GroupType.admin)),
):
    """
    Delete group from database.
    This will remove the group from all users but won't delete any user.

    `GroupTypes` groups can not be deleted.

    **This endpoint is only usable by administrators**
    """

    if group_id in set(item.value for item in GroupType):
        raise HTTPException(
            status_code=400,
            detail="GroupTypes groups can not be deleted",
        )

    await cruds_groups.delete_membership_by_group_id(group_id=group_id, db=db)
    await cruds_groups.delete_group(db=db, group_id=group_id)


@router.post(
    "/groups/{group_id}/logo",
    status_code=204,
)
async def create_group_logo(
    group_id: str,
    image: UploadFile,
    db: AsyncSession = Depends(get_db),
    user: models_users.CoreUser = Depends(is_user_in(GroupType.admin)),
):
    """
    Upload a logo for a group.

    **This endpoint is only usable by administrators**
    """

    group = await cruds_groups.get_group_by_id(db=db, group_id=group_id)
    if not group:
        raise HTTPException(status_code=404, detail="Group not found")

    await compress_and_save_image_file(
        upload_file=image,
        directory="groups/logos",
        filename=group_id,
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


@router.get(
    "/groups/{group_id}/logo",
    response_class=FileResponse,
    responses=FILE_RESPONSE,
    status_code=200,
)
async def read_user_profile_picture(
    group_id: str,
    db: AsyncSession = Depends(get_db),
    user: models_users.CoreUser = Depends(is_user()),
):
    """
    Get the logo of a group.

    **User must be authenticated**
    """

    group = await cruds_groups.get_group_by_id(db=db, group_id=group_id)
    if not group:
        raise HTTPException(status_code=404, detail="Group not found")

    return await get_file_from_data(
        directory="groups/logos",
        filename=group_id,
        default_asset="assets/images/default_profile_picture.png",
        raise_http_exception=True,
    )
