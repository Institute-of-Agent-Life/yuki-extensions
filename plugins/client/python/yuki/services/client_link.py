"""The pairing link, under the name install.sh and deploy/pair.sh import it by."""

from urllib.parse import urlencode


def pairing_link(server: str, code: str) -> str:
    """What Yuki Desktop opens or reads from pasted text: this server and a one-time code."""
    return "yuki://pair?" + urlencode({"server": server, "code": code})
