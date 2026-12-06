"""The page a logout answers, and how a browser would post its form."""

import re
from html import unescape

from tests.support.lobby import a_client

A_FORM = {"content-type": "application/x-www-form-urlencoded"}
END_SESSION = a_client()
_HIDDEN_FIELD = re.compile(r'<input type="hidden" name="([^"]+)" value="([^"]*)">')


def posted_fields(page: str) -> dict[str, str]:
    """The hidden fields of the page's one form, as a browser would post them."""
    return {name: unescape(value) for name, value in _HIDDEN_FIELD.findall(page)}
