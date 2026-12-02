"""Domain and application exceptions."""

from __future__ import annotations


class ReconciliationError(Exception):
    """Base exception for the reconciliation engine."""

    status_code: int = 500
    error_type: str = "urn:ledger-reconciliation:error:internal"
    title: str = "Internal Error"

    def __init__(self, message: str, *, details: dict[str, object] | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.details = details or {}


class ValidationError(ReconciliationError):
    """Raised when input data fails domain validation."""

    status_code = 400
    error_type = "urn:ledger-reconciliation:error:validation"
    title = "Validation Error"


class InvalidMoneyError(ValidationError):
    """Raised when a monetary amount cannot be parsed cleanly into exact integer cents."""

    error_type = "urn:ledger-reconciliation:error:invalid-money"
    title = "Invalid Monetary Amount"


class UnsupportedFormatError(ReconciliationError):
    """Raised when an uploaded file format or media type is unsupported."""

    status_code = 415
    error_type = "urn:ledger-reconciliation:error:unsupported-format"
    title = "Unsupported Media Format"


class PayloadTooLargeError(ReconciliationError):
    """Raised when an uploaded payload exceeds the configured size limit."""

    status_code = 413
    error_type = "urn:ledger-reconciliation:error:payload-too-large"
    title = "Payload Too Large"


class ConflictError(ReconciliationError):
    """Raised on idempotency key mismatch or conflicting state."""

    status_code = 409
    error_type = "urn:ledger-reconciliation:error:conflict"
    title = "Conflict"


class NotFoundError(ReconciliationError):
    """Raised when a requested resource does not exist."""

    status_code = 404
    error_type = "urn:ledger-reconciliation:error:not-found"
    title = "Not Found"


class InvalidStateTransitionError(ConflictError):
    """Raised when a discrepancy or entity cannot transition to the requested state."""

    error_type = "urn:ledger-reconciliation:error:invalid-transition"
    title = "Invalid State Transition"
