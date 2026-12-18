"""Exceptions whose public message is safe for clients and logs."""


class HarnessError(Exception):
    """Report a stable machine code and a short, context-free explanation."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message

    def as_dict(self) -> dict[str, str]:
        return {"code": self.code, "message": self.message}
