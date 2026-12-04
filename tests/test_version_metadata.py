from importlib.metadata import version

from unfrag import __version__


def test_application_version_matches_installed_package_metadata():
    assert __version__ == version("unfrag-dark")
