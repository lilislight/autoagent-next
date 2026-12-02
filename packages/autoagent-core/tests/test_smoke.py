import autoagent
import autoagent.core


def test_import_and_version() -> None:
    assert autoagent.core.__version__ == "0.1.0"
    assert autoagent.__file__ is None
