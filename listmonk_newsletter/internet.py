"""
Retries until internet connectivity returns before running the scheduled newsletter job.
Needed on home hardware where overnight router drops would otherwise skip a scheduled run.
"""

import socket

from tenacity import retry, retry_if_exception_type, stop_after_delay, wait_exponential

# wait up to 8 hours in case the internet drops overnight
MAX_WAIT_SECONDS = 60 * 60 * 8
CONNECTIVITY_CHECK_HOST = "google.com"
CONNECTIVITY_CHECK_PORT = 80
CONNECTIVITY_TIMEOUT_SECONDS = 5.0


class NoInternetConnectionError(Exception):
    pass


@retry(
    wait=wait_exponential(),
    stop=stop_after_delay(MAX_WAIT_SECONDS),
    retry=retry_if_exception_type(NoInternetConnectionError),
)
def wait_for_internet_connection() -> None:
    if is_internet_connected():
        return

    raise NoInternetConnectionError("no internet connection")


def is_internet_connected() -> bool:
    try:
        with socket.create_connection(
            (CONNECTIVITY_CHECK_HOST, CONNECTIVITY_CHECK_PORT),
            timeout=CONNECTIVITY_TIMEOUT_SECONDS,
        ):
            return True
    except OSError:
        return False
