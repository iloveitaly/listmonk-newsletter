"Test listmonk-newsletter package import and version"

import listmonk_newsletter


def test_import() -> None:
    "Test that the package can be imported"

    assert isinstance(listmonk_newsletter.__name__, str)


def test_version() -> None:
    "Test that the version is available"

    assert isinstance(listmonk_newsletter.__version__, str)
