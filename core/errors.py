from uuid import uuid4


class AccessDenied(Exception):
    """Keep internal denial reasons out of user-visible error messages."""

    def __init__(self, reason: str = "not_authorized") -> None:
        self.reason = reason
        self.correlation_id = uuid4()
        super().__init__("access_denied")

    def as_public(self) -> dict[str, str]:
        return {"code": "access_denied", "correlation_id": str(self.correlation_id)}
