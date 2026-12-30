import uuid
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

from fastapi import Depends, HTTPException
from fastapi.responses import FileResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.associations import cruds_associations
from app.core.feed import utils_feed
from app.core.groups.groups_type import AccountType
from app.core.notification.schemas_notification import Message
from app.core.notification.utils_notification import get_topic_by_root_and_identifier
from app.core.permissions.type_permissions import ModulePermissions
from app.core.tickets import cruds_tickets
from app.core.users import models_users
from app.core.utils.config import Settings
from app.core.utils.security import generate_token
from app.dependencies import (
    get_db,
    get_notification_manager,
    get_notification_tool,
    get_settings,
    is_user,
    is_user_allowed_to,
    is_user_in_association,
)
from app.modules.calendar import (
    cruds_calendar,
    models_calendar,
    schemas_calendar,
    utils_calendar,
)
from app.modules.calendar.factory_calendar import CalendarFactory
from app.modules.calendar.types_calendar import Decision
from app.modules.calendar.utils_calendar import delete_event_feed_news
from app.types.content_type import ContentType
from app.types.exceptions import NewlyAddedObjectInDbNotFoundError
from app.types.module import Module
from app.types.upload import FILE_RESPONSE, UploadFile
from app.utils.communication.notifications import NotificationManager, NotificationTool
from app.utils.tools import (
    compress_and_save_image_file,
    delete_file_from_data,
    get_file_from_data,
    has_user_permission,
    is_user_member_of_an_association,
)


class CalendarPermissions(ModulePermissions):
    access_calendar = "access_calendar"
    manage_events = "manage_events"
    create_ical = "create_ical"


module = Module(
    root=utils_calendar.root,
    tag="Calendar",
    default_allowed_account_types=[AccountType.student, AccountType.staff],
    factory=CalendarFactory(),
    permissions=CalendarPermissions,
)


@module.router.get(
    "/calendar/events/",
    response_model=list[schemas_calendar.EventCompleteTicketUrl],
    status_code=200,
)
async def get_events(
    db: AsyncSession = Depends(get_db),
    user: models_users.CoreUser = Depends(
        is_user_allowed_to([CalendarPermissions.manage_events]),
    ),
):
    """Get all events from the database."""
    return await cruds_calendar.get_all_events(db=db)


@module.router.get(
    "/calendar/events/confirmed",
    response_model=list[schemas_calendar.EventCompleteTicketUrl],
    status_code=200,
)
async def get_confirmed_events(
    db: AsyncSession = Depends(get_db),
    user: models_users.CoreUser = Depends(
        is_user_allowed_to([CalendarPermissions.access_calendar]),
    ),
):
    """
    Get all confirmed events.

    **Usable by every member**
    """
    return await cruds_calendar.get_confirmed_events(db=db)


@module.router.get(
    "/calendar/events/associations/{association_id}",
    response_model=list[schemas_calendar.EventCompleteTicketUrl],
    status_code=200,
)
async def get_association_events(
    association_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    user: models_users.CoreUser = Depends(is_user_in_association),
):
    """
    Get the booking of the association

    **Usable by members of the association**
    """

    return await cruds_calendar.get_events_by_association(
        db=db,
        association_id=association_id,
    )


@module.router.get(
    "/calendar/events/{event_id}",
    response_model=schemas_calendar.EventCompleteTicketUrl,
    status_code=200,
)
async def get_event_by_id(
    event_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    user: models_users.CoreUser = Depends(
        is_user_allowed_to([CalendarPermissions.access_calendar]),
    ),
):
    """
    Get an event's information by its id.

    **Non approved events are only accessible for BDE or the event's association members**
    """

    event = await cruds_calendar.get_event(db=db, event_id=event_id)

    if event is None:
        raise HTTPException(status_code=404)

    if event.decision != Decision.approved:
        if not is_user_member_of_an_association(
            user=user,
            association=event.association,
        ) and not (
            await has_user_permission(
                user=user,
                permission_name=CalendarPermissions.manage_events,
                db=db,
            )
        ):
            raise HTTPException(
                status_code=403,
                detail="You are not allowed to access this event",
            )

    return event


@module.router.get(
    "/calendar/events/{event_id}/ticket-url",
    response_model=schemas_calendar.EventTicketUrl,
    status_code=200,
)
async def get_event_ticket_url(
    event_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    user: models_users.CoreUser = Depends(
        is_user_allowed_to([CalendarPermissions.access_calendar]),
    ),
):
    event = await cruds_calendar.get_event(db=db, event_id=event_id)

    if event is None:
        raise HTTPException(status_code=404, detail="Event does not exist")

    if event.ticket_url_opening is None or event.ticket_url_opening > datetime.now(UTC):
        raise HTTPException(status_code=400, detail="Event ticket is not open")

    if event.ticket_url is None:
        raise HTTPException(status_code=400, detail="Event does not have a ticket url")

    return schemas_calendar.EventTicketUrl(ticket_url=event.ticket_url)


@module.router.get(
    "/calendar/events/{event_id}/image",
    response_class=FileResponse,
    responses=FILE_RESPONSE,
    status_code=200,
)
async def get_event_image(
    event_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    user: models_users.CoreUser = Depends(
        is_user_allowed_to([CalendarPermissions.access_calendar]),
    ),
):
    """
    Get the image of an event

    **The user must be authenticated to use this endpoint**
    """
    event = await cruds_calendar.get_event(db=db, event_id=event_id)
    if event is None:
        raise HTTPException(
            status_code=404,
            detail="The event does not exist",
        )
    if not is_user_member_of_an_association(
        user=user,
        association=event.association,
    ) and not (
        await has_user_permission(
            user=user,
            permission_name=CalendarPermissions.manage_events,
            db=db,
        )
    ):
        raise HTTPException(
            status_code=403,
            detail="You are not allowed to access this event",
        )

    return await get_file_from_data(
        directory="event",
        filename=event_id,
        raise_http_exception=True,
    )


@module.router.post(
    "/calendar/events/{event_id}/image",
    status_code=204,
)
async def create_event_image(
    event_id: uuid.UUID,
    image: UploadFile,
    user: models_users.CoreUser = Depends(
        is_user_allowed_to([CalendarPermissions.access_calendar]),
    ),
    db: AsyncSession = Depends(get_db),
):
    """
    Add an image to an event

    **The user must be authenticated to use this endpoint**
    """
    event = await cruds_calendar.get_event(db=db, event_id=event_id)
    if event is None:
        raise HTTPException(
            status_code=404,
            detail="The event does not exist",
        )
    if not is_user_member_of_an_association(
        user=user,
        association=event.association,
    ) and not (
        await has_user_permission(
            user=user,
            permission_name=CalendarPermissions.manage_events,
            db=db,
        )
    ):
        raise HTTPException(
            status_code=403,
            detail="You are not allowed to access this event",
        )

    await compress_and_save_image_file(
        upload_file=image,
        directory="event",
        filename=event_id,
        accepted_content_types=[
            ContentType.jpg,
            ContentType.png,
            ContentType.webp,
        ],
        max_file_size=1024 * 1024 * 5,  # 5 MB
        height=315,
        width=851,
        quality=85,
        fit=True,
    )


@module.router.post(
    "/calendar/events/",
    response_model=schemas_calendar.EventCompleteTicketUrl,
    status_code=201,
)
async def add_event(
    event: schemas_calendar.EventBaseCreation,
    db: AsyncSession = Depends(get_db),
    user: models_users.CoreUser = Depends(
        is_user_allowed_to([CalendarPermissions.access_calendar]),
    ),
    settings: Settings = Depends(get_settings),
    notification_tool: NotificationTool = Depends(get_notification_tool),
    notification_manager: NotificationManager = Depends(get_notification_manager),
):
    """
    Add an event to the calendar.
    """
    association = await cruds_associations.get_association_by_id(
        db=db,
        association_id=event.association_id,
    )
    if association is None:
        raise HTTPException(status_code=404, detail="Association not found")
    if not is_user_member_of_an_association(
        user=user,
        association=association,
    ):
        raise HTTPException(
            status_code=403,
            detail="You are not allowed to add events to this association",
        )

    event_id = uuid.uuid4()

    decision = Decision.approved
    if settings.school.require_event_confirmation:
        decision = Decision.pending

    ticket_url_opening = event.ticket_url_opening
    ticket_url = event.ticket_url

    # A TicketEvent id can be provided for this CalendarEvent
    if event.ticket_event_id:
        ticket_event = await cruds_tickets.get_event_simple_by_id(
            event_id=event.ticket_event_id,
            db=db,
        )
        if ticket_event is None:
            raise HTTPException(status_code=404, detail="Ticket event not found")
        ticket_url_opening = ticket_event.open_datetime

    db_event = models_calendar.Event(
        id=event_id,
        name=event.name,
        association_id=event.association_id,
        applicant_id=user.id,
        start=event.start,
        end=event.end,
        all_day=event.all_day,
        location=event.location,
        description=event.description,
        decision=decision,
        recurrence_rule=event.recurrence_rule,
        ticket_url=ticket_url,
        ticket_url_opening=ticket_url_opening,
        ticket_event_id=event.ticket_event_id,
        notification=event.notification,
    )

    await cruds_calendar.add_event(event=db_event, db=db)

    await db.flush()

    created_event = await cruds_calendar.get_event(db=db, event_id=event_id)
    if created_event is None:
        raise NewlyAddedObjectInDbNotFoundError("event")

    if decision == Decision.approved:
        feed_module = "tickets" if event.ticket_event_id else utils_calendar.root
        feed_module_object_id = event.ticket_event_id or event_id

        await utils_calendar.add_event_to_feed(
            event=created_event,
            db=db,
            notification_tool=notification_tool,
            feed_module=feed_module,
            feed_module_object_id=feed_module_object_id,
        )
        if event.notification:
            ticket_date = (
                f", SG le {ticket_url_opening.astimezone(ZoneInfo('Europe/Paris')).strftime('%d/%m/%Y à %H:%M')}"
                if ticket_url_opening
                else ""
            )
            message = Message(
                title=f"📅 Event - {event.name}",
                content=f"Nouvel événement : {event.name} organisé par {association.name}{ticket_date}.",
                action_module=module.root,
            )
            topic = await get_topic_by_root_and_identifier(
                module_root=utils_calendar.root,
                topic_identifier=str(association.id),
                db=db,
            )
            if topic is None:
                # This means that the association never created an event before, we have thus
                # never registred its topic
                topic_id = uuid.uuid4()
                await notification_manager.register_new_topic(
                    topic_id=topic_id,
                    name=f"📅 Event - {association.name}",
                    module_root=utils_calendar.root,
                    topic_identifier=str(association.id),
                    restrict_to_group_id=None,
                    restrict_to_members=True,
                    db=db,
                )
            else:
                topic_id = topic.id
            await notification_tool.send_notification_to_topic(
                topic_id=topic_id,
                message=message,
            )

    return created_event


@module.router.patch(
    "/calendar/events/{event_id}",
    status_code=204,
)
async def edit_event(
    event_id: uuid.UUID,
    event_edit: schemas_calendar.EventEdit,
    db: AsyncSession = Depends(get_db),
    user: models_users.CoreUser = Depends(
        is_user_allowed_to([CalendarPermissions.access_calendar]),
    ),
    notification_tool: NotificationTool = Depends(get_notification_tool),
):
    """
    Edit an event.

    **Only usable by admins or members of the event's association**
    """
    old_event = await cruds_calendar.get_event(db=db, event_id=event_id)

    if old_event is None:
        raise HTTPException(status_code=404, detail="Event not found")

    if event_edit.ticket_event_id:
        if bool(event_edit.ticket_url) or event_edit.ticket_url_opening:
            raise HTTPException(
                status_code=400,
                detail="ticket_url and ticket_url_opening should not be provided when ticket_event_id is provided",
            )
        ticket_event = await cruds_tickets.get_event_simple_by_id(
            event_id=event_edit.ticket_event_id,
            db=db,
        )
        if ticket_event is None:
            raise HTTPException(status_code=404, detail="Ticket event not found")
        event_edit.ticket_url_opening = ticket_event.open_datetime

    elif (event_edit.ticket_url_opening and not bool(event_edit.ticket_url)) or (
        bool(event_edit.ticket_url) and not event_edit.ticket_url_opening
    ):
        raise HTTPException(
            status_code=400,
            detail="Ticket URL and opening time must be provided together",
        )

    if event_edit.ticket_event_id:
        # We want to set the ticket_url to None when a ticket_event_id is provided
        event_edit.ticket_url = None
    elif bool(event_edit.ticket_url):
        # We want to force the ticket_event_id to None when a ticket_url is provided
        event_edit.ticket_event_id = None

    has_user_calendar_admin_access = await has_user_permission(
        user,
        CalendarPermissions.manage_events,
        db,
    )

    if (
        not is_user_member_of_an_association(
            user=user,
            association=old_event.association,
        )
        and not has_user_calendar_admin_access
    ):
        raise HTTPException(
            status_code=403,
            detail="You are not allowed to edit this event",
        )

    new_decision = old_event.decision
    if old_event.decision != Decision.pending and not has_user_calendar_admin_access:
        # If the event is not pending and the user is not a member of the group BDE, we will change the decision back to pending
        new_decision = Decision.pending

    await cruds_calendar.edit_event(
        event_id=event_id,
        event=event_edit,
        decision=new_decision,
        db=db,
    )
    event_db = await cruds_calendar.get_event(db=db, event_id=event_id)
    if event_db is None:
        raise NewlyAddedObjectInDbNotFoundError("event")

    if old_event.decision != Decision.pending and not has_user_calendar_admin_access:
        # We want to remove the feed related news if the event was previously approved
        news = await utils_feed.get_news_by_news_related_module_root_and_news_related_module_object_id(
            news_related_module_root=module.root,
            news_related_module_object_id=event_id,
            db=db,
        )
        if news is not None:
            await delete_event_feed_news(
                news_id=news.id,
                db=db,
            )
    else:
        # If we approve the event directly, we want to update the feed news

        new_feed_module = "tickets" if event_db.ticket_event_id else utils_calendar.root
        new_feed_module_object_id = event_db.ticket_event_id or event_id

        news = await utils_feed.get_news_by_news_related_module_root_and_news_related_module_object_id(
            news_related_module_root=utils_calendar.root,
            news_related_module_object_id=event_db.id,
            db=db,
        )

        if news is not None:
            if (
                new_feed_module != news.module
                or new_feed_module_object_id != news.module_object_id
            ):
                await utils_feed.update_news_module_and_object_id(
                    news_id=news.id,
                    new_module=new_feed_module,
                    new_module_object_id=new_feed_module_object_id,
                    db=db,
                )

            await utils_calendar.edit_event_feed_news(
                news_id=news.id,
                event=event_db,
                db=db,
                notification_tool=notification_tool,
            )


@module.router.patch(
    "/calendar/events/{event_id}/reply/{decision}",
    status_code=204,
)
async def confirm_event(
    event_id: uuid.UUID,
    decision: Decision,
    db: AsyncSession = Depends(get_db),
    user: models_users.CoreUser = Depends(
        is_user_allowed_to([CalendarPermissions.manage_events]),
    ),
    notification_tool: NotificationTool = Depends(get_notification_tool),
    notification_manager: NotificationManager = Depends(get_notification_manager),
    settings: Settings = Depends(get_settings),
):
    """
    Give a decision to an event.

    **Only usable by admins**
    """
    event = await cruds_calendar.get_event(db=db, event_id=event_id)

    if event is None:
        raise HTTPException(status_code=404)

    await cruds_calendar.confirm_event(
        event_id=event_id,
        decision=decision,
        db=db,
        settings=settings,
    )

    if decision == Decision.approved:
        feed_module = "tickets" if event.ticket_event_id else utils_calendar.root
        feed_module_object_id = event.ticket_event_id or event.id

        await utils_calendar.add_event_to_feed(
            event=event,
            db=db,
            notification_tool=notification_tool,
            feed_module=feed_module,
            feed_module_object_id=feed_module_object_id,
        )
        if event.notification:
            association = await cruds_associations.get_association_by_id(
                db=db,
                association_id=event.association_id,
            )
            if association is None:
                raise HTTPException(status_code=404, detail="Association not found")
            ticket_date = (
                f", SG le {event.ticket_url_opening.astimezone(ZoneInfo('Europe/Paris')).strftime('%d/%m/%Y à %H:%M')}"
                if event.ticket_url_opening
                else ""
            )
            message = Message(
                title=f"📅 Event - {event.name}",
                content=f"Nouvel événement : {event.name} organisé par {association.name}{ticket_date}.",
                action_module=module.root,
            )
            topic = await get_topic_by_root_and_identifier(
                module_root=utils_calendar.root,
                topic_identifier=str(association.id),
                db=db,
            )
            if topic is None:
                # This means that the association never created an event before, we have thus
                # never registred its topic
                topic_id = uuid.uuid4()
                await notification_manager.register_new_topic(
                    topic_id=topic_id,
                    name=f"📅 Event - {association.name}",
                    module_root=utils_calendar.root,
                    topic_identifier=str(association.id),
                    restrict_to_group_id=None,
                    restrict_to_members=True,
                    db=db,
                )
            else:
                topic_id = topic.id
            await notification_tool.send_notification_to_topic(
                topic_id=topic_id,
                message=message,
            )


@module.router.delete(
    "/calendar/events/{event_id}",
    status_code=204,
)
async def delete_event(
    event_id,
    db: AsyncSession = Depends(get_db),
    user: models_users.CoreUser = Depends(
        is_user_allowed_to([CalendarPermissions.access_calendar]),
    ),
    settings: Settings = Depends(get_settings),
):
    """
    Remove an event.

    **Only usable by admins or, if the event is pending, members of the event's association**
    """
    event = await cruds_calendar.get_event(db=db, event_id=event_id)

    if event is None:
        raise HTTPException(status_code=404)

    has_user_calendar_admin_access = await has_user_permission(
        user,
        CalendarPermissions.manage_events,
        db,
    )
    is_user_member_of_the_event_association = is_user_member_of_an_association(
        user=user,
        association=event.association,
    )

    if has_user_calendar_admin_access or (
        is_user_member_of_the_event_association and event.decision == Decision.pending
    ):
        await cruds_calendar.delete_event(
            event_id=event_id,
            db=db,
            settings=settings,
        )
        news = await utils_feed.get_news_by_news_related_module_root_and_news_related_module_object_id(
            news_related_module_root=utils_calendar.root,
            news_related_module_object_id=event_id,
            db=db,
        )
        if news is not None:
            await utils_feed.delete_feed_news(
                news_id=news.id,
                db=db,
            )

        await delete_file_from_data(
            directory="event",
            filename=event_id,
        )
    else:
        raise HTTPException(
            status_code=403,
            detail="You are not allowed to delete this event",
        )


@module.router.get(
    "/calendar/ical-url",
    response_model=schemas_calendar.IcalSecret,
    status_code=200,
)
async def get_ical_url(
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
    user: models_users.CoreUser = Depends(is_user()),
):
    """
    Generate a unique ical url for the user
    """

    secret_db = await cruds_calendar.get_ical_secret_by_user_id(user_id=user.id, db=db)

    if secret_db is None:
        secret = generate_token()
        await cruds_calendar.add_ical_secret(user_id=user.id, secret=secret, db=db)
    else:
        secret = secret_db.secret

    return schemas_calendar.IcalSecret(
        secret=f"{settings.CLIENT_URL}calendar/ical?secret={secret}",
    )


@module.router.post(
    "/calendar/ical/create",
    status_code=204,
)
async def recreate_ical_file(
    db: AsyncSession = Depends(get_db),
    user: models_users.CoreUser = Depends(
        is_user_allowed_to([CalendarPermissions.create_ical]),
    ),
    settings: Settings = Depends(get_settings),
):
    """
    Create manually the icalendar file

    **Only usable by global admins**
    """

    events = await cruds_calendar.get_all_events(db)
    await utils_calendar.create_icalendar_file(all_events=events, settings=settings)


@module.router.get(
    "/calendar/ical",
    response_class=FileResponse,
    responses=FILE_RESPONSE,
    status_code=200,
)
async def get_icalendar_file(
    secret: str,
    db: AsyncSession = Depends(get_db),
):
    """Get the icalendar file corresponding to the event in the database."""

    existing_secret = await cruds_calendar.get_ical_secret_by_secret(
        secret=secret,
        db=db,
    )
    if existing_secret is None:
        raise HTTPException(status_code=403, detail="Invalid secret")

    return FileResponse(utils_calendar.calendar_file_path)
