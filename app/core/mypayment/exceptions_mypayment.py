from uuid import UUID

from app.core.checkout.types_checkout import HelloAssoConfigName
from app.core.mypayment.types_mypayment import RequestType


class WalletNotFoundOnUpdateError(Exception):
    """
    Exception raised when a wallet is not found during an update operation.
    This should lead to an internal server error response and a rollback of the transaction.
    """

    def __init__(self, wallet_id: UUID):
        super().__init__(f"Wallet {wallet_id} not found when updating")


class InvoiceNotFoundAfterCreationError(Exception):
    """
    Exception raised when an invoice is not found after its creation.
    This should lead to an internal server error response and a rollback of the transaction.
    """

    def __init__(self, invoice_id: UUID):
        super().__init__(f"Invoice {invoice_id} not found after creation")


class ReferencedStructureNotFoundError(Exception):
    """
    Exception raised when a referenced structure is not found.
    This should lead to an internal server error response and a rollback of the transaction.
    """

    def __init__(self, structure_id: UUID):
        super().__init__(f"Referenced structure {structure_id} not found")


class UnexpectedError(Exception):
    pass


class TransferNotFoundByCallbackError(Exception):
    def __init__(self, checkout_id: UUID):
        super().__init__(f"User transfer {checkout_id} not found.")


class TransferTotalDontMatchInCallbackError(Exception):
    def __init__(self, transfer_id: UUID):
        super().__init__(
            f"User transfer {transfer_id} amount does not match the paid amount",
        )


class TransferAlreadyConfirmedInCallbackError(Exception):
    def __init__(self, transfer_id: UUID):
        super().__init__(
            f"User transfer {transfer_id} has already been confirmed",
        )


class PaymentUserNotFoundError(Exception):
    def __init__(self, user_id: str):
        super().__init__(
            f"User {user_id} does not have a payment account",
        )


class InvalidRequestTypeError(Exception):
    def __init__(self, request_type: RequestType):
        super().__init__(
            f"Request type {request_type.name} is not supported",
        )


class InvalidCheckoutToolError(Exception):
    def __init__(self, name: HelloAssoConfigName):
        super().__init__(
            f"Checkout tool {name.name} is not supported",
        )


class InvalidPaymentTotalError(Exception):
    def __init__(self, total: int):
        super().__init__(
            f"Payment total must be strictly positive, got {total}",
        )
