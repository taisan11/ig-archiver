from instagrapi.exceptions import (
    ChallengeRequired,
    ClientThrottledError,
    FeedbackRequired,
    LoginRequired,
    PleaseWaitFewMinutes,
)

THROTTLE_ERRORS = (ClientThrottledError, PleaseWaitFewMinutes, FeedbackRequired)
AUTH_ERRORS = (LoginRequired, ChallengeRequired)
ACCOUNT_ERRORS = THROTTLE_ERRORS + AUTH_ERRORS


class PartialArchiveError(RuntimeError):
    """Other targets were processed, but the run was not fully successful."""

    def __init__(self, errors: list[str], archived: int):
        self.archived = archived
        super().__init__(f"archived={archived}; " + "; ".join(errors))
