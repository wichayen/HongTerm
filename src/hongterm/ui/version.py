from importlib.metadata import PackageNotFoundError, version


def app_version() -> str:
    try:
        return version("hongterm")
    except PackageNotFoundError:  # started from a source tree that is not installed
        return "(development)"
