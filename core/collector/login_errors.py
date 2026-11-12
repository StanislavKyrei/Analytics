"""Login errors without Telethon: `accounts.py` catches them, `telegram.py` raises them."""


class LoginError(Exception):
    """A login step failed; the text is Russian, safe to show, and has no Telethon message."""


class CodeExpired(LoginError):
    """The login code expired: a new one must be requested."""


class LoginFloodWait(LoginError):
    """Telegram asks to wait `seconds` before the next attempt."""

    def __init__(self, seconds: int) -> None:
        super().__init__(f"Telegram просит подождать {seconds} с")
        self.seconds = seconds
