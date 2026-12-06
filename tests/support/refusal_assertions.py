"""What every refused sign-in answers, whichever store refused it."""

from http import HTTPStatus

from httpx2 import Response as BrowserAnswer


def assert_redirects_to_the_page_that_names_the_refusal(
    answer: BrowserAnswer, location: str
) -> None:
    assert answer.status_code == HTTPStatus.SEE_OTHER
    assert answer.headers["location"] == location
    assert answer.content == b""


def assert_sets_no_session_cookie_and_keeps_only_what_the_library_cleared(
    answer: BrowserAnswer,
) -> None:
    (cleared,) = answer.headers.get_list("set-cookie")
    assert cleared.startswith("__Host-")
    assert "Max-Age=0" in cleared
