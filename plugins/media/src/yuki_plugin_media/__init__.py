"""Yuki's media plugin on the published Python SDK 1.4: the outcomes every module of it shares."""


class Unavailable(Exception):
    """What keeps a voice from being heard; its message is the call's error."""


class Cancelled(Exception):
    """The work was withdrawn: every source it served was forgotten."""


class Refused(Exception):
    """The Host answered a request of this worker with an error, which does not say whether the Host took it."""


class NotSent(Refused):
    """The request never reached the Host's handling: this worker did not send it, or the Host answered it before
    running anything for it (yuki-core src/host/process.rs:433-441)."""


class Unanswered(Exception):
    """The Host gave no answer to a request in the time the request had."""
