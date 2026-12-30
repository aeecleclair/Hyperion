from datetime import datetime
from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import (
    BaseModel,
    Field,
    NonNegativeInt,
    field_validator,
)

from app.core.mypayment.types_mypayment import RequestType
from app.core.tickets.types_tickets import AnswerType
from app.core.users import schemas_users


class Session(BaseModel):
    id: UUID
    event_id: UUID
    name: str
    start_datetime: datetime
    disabled: bool


class SessionComplete(Session):
    """
    Correspond to a Session in the database
    """

    quota: int | None


class SessionPublic(Session):
    sold_out: bool


class SessionAdmin(SessionComplete):
    tickets_in_checkout: int
    tickets_sold: int


class SessionCreate(BaseModel):
    name: str
    start_datetime: datetime

    quota: int | None = None


class SessionUpdate(BaseModel):
    name: str | None = None
    start_datetime: datetime | None = None
    quota: int | None = None
    disabled: bool | None = None


class Category(BaseModel):
    id: UUID
    event_id: UUID
    name: str
    price: int
    required_membership: UUID | None
    disabled: bool


class CategoryComplete(Category):
    """
    Correspond to a Category in the database
    """

    quota: int | None


class CategoryPublic(Category):
    sold_out: bool


class CategoryAdmin(CategoryComplete):
    tickets_in_checkout: int
    tickets_sold: int


class CategoryCreate(BaseModel):
    name: str
    price: int
    quota: int | None = None
    required_membership: UUID | None = None

    @field_validator("price")
    def null_or_greater_than_one_euro(cls, v: int) -> int:
        if v != 0 and v < 100:
            raise ValueError("Price must be zero or greater than one euro")  # noqa: TRY003
        return v


class CategoryUpdate(BaseModel):
    name: str | None = None
    # price can not be updated if there are already checkouts or tickets for this category
    price: int | None = None
    quota: int | None = None
    required_membership: UUID | None = None
    disabled: bool | None = None

    @field_validator("price")
    def null_or_greater_than_one_euro(cls, v: int | None) -> int | None:
        if v != 0 and v is not None and v < 100:
            raise ValueError("Price must be zero or greater than one euro")  # noqa: TRY003
        return v


class Question(BaseModel):
    id: UUID
    event_id: UUID
    question: str
    answer_type: AnswerType
    price: int | None
    required: bool
    disabled: bool


class QuestionPublic(Question):
    pass


class QuestionAdmin(Question):
    pass


class QuestionCreate(BaseModel):
    question: str
    answer_type: AnswerType
    price: NonNegativeInt | None = None
    required: bool


class QuestionUpdate(BaseModel):
    question: str | None = None
    # answer_type can not be updated if there are already answers for this question
    answer_type: AnswerType | None = None
    # price can not be updated if there are already answers for this question
    price: NonNegativeInt | None = None
    required: bool | None = None
    disabled: bool | None = None


class EventSimple(BaseModel):
    id: UUID
    name: str

    store_id: UUID

    open_datetime: datetime
    close_datetime: datetime | None

    disabled: bool


class EventWithoutSessionsAndCategories(EventSimple):
    quota: int | None


class EventComplete(EventWithoutSessionsAndCategories):
    sessions: list[SessionComplete]
    categories: list[CategoryComplete]
    questions: list[Question]


class EventPublic(EventSimple):
    sessions: list[SessionPublic]
    categories: list[CategoryPublic]
    questions: list[QuestionPublic]

    sold_out: bool


class EventAdmin(EventWithoutSessionsAndCategories):
    sessions: list[SessionAdmin]
    categories: list[CategoryAdmin]
    questions: list[QuestionAdmin]

    tickets_in_checkout: int
    tickets_sold: int


class EventCreate(BaseModel):
    store_id: UUID
    name: str
    quota: int | None = None
    open_datetime: datetime
    close_datetime: datetime | None = None
    sessions: list[SessionCreate]
    categories: list[CategoryCreate]
    questions: list[QuestionCreate]


class EventUpdate(BaseModel):
    name: str | None = None
    quota: int | None = None
    open_datetime: datetime | None = None
    close_datetime: datetime | None = None
    disabled: bool | None = None


class AnswerText(BaseModel):
    answer_type: Literal[AnswerType.TEXT]
    answer: str

    @property
    def answer_value(self) -> str:
        return str(self.answer)


class AnswerNumber(BaseModel):
    answer_type: Literal[AnswerType.NUMBER]
    answer: int

    @property
    def answer_value(self) -> str:
        return str(self.answer)


class AnswerBoolean(BaseModel):
    answer_type: Literal[AnswerType.BOOLEAN]
    answer: bool

    @property
    def answer_value(self) -> str:
        return str(self.answer)


class AnswerCreate(BaseModel):
    question_id: UUID
    answer: Annotated[
        AnswerText | AnswerNumber | AnswerBoolean,
        Field(discriminator="answer_type"),
    ]

    @field_validator("answer", mode="before")
    @classmethod
    def _wrap_scalar_answer(cls, value: Any) -> Any:
        if isinstance(value, (dict, BaseModel)):
            return value
        # bool must be checked before int because bool is a subclass of int
        if isinstance(value, bool):
            return {"answer_type": AnswerType.BOOLEAN, "answer": value}
        if isinstance(value, int):
            return {"answer_type": AnswerType.NUMBER, "answer": value}
        if isinstance(value, str):
            return {"answer_type": AnswerType.TEXT, "answer": value}
        return value


class Answer(AnswerCreate):
    id: UUID

    @classmethod
    def from_answer_value(
        cls,
        id_: UUID,
        question_id: UUID,
        value: str,
        answer_type: AnswerType,
    ) -> "Answer":
        return cls.model_validate(
            {
                "id": id_,
                "question_id": question_id,
                "answer": {"answer_type": answer_type, "answer": value},
            },
        )


class Ticket(BaseModel):
    id: UUID
    user_id: str

    price: int

    scanned: bool

    event_id: UUID
    category_id: UUID
    session_id: UUID

    category: Category
    session: Session
    user: schemas_users.CoreUserSimple
    answers: list[Answer]


class TicketComplete(Ticket):
    event: EventSimple


class Checkout(BaseModel):
    category_id: UUID
    session_id: UUID
    answers: list[AnswerCreate]
    mypayment_request_method: RequestType
    mypayment_transfer_redirect_url: str


class CheckoutResponse(BaseModel):
    price: int
    expiration: datetime
    payment_url: str | None


class TicketChangeOverInvitation(BaseModel):
    ticket_id: UUID
    email: str


class TicketChangeOverContent(BaseModel):
    ticket_id: UUID
    new_user_id: str
    token: str
