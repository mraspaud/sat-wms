"""The server shows its own log without anybody having to configure logging."""
import logging

import pytest

from sat_wms.logs import configure_logging


@pytest.fixture
def sat_wms_logger():
    """The ``sat_wms`` logger without handlers, restored afterwards."""
    logger = logging.getLogger("sat_wms")
    handlers, level, propagate = logger.handlers[:], logger.level, logger.propagate
    logger.handlers.clear()
    logger.setLevel(logging.NOTSET)
    yield logger
    logger.handlers[:] = handlers
    logger.setLevel(level)
    logger.propagate = propagate


@pytest.fixture(autouse=True)
def bare_root(sat_wms_logger):
    """A root logger without handlers, as under a plain ``uvicorn sat_wms.app:app``.

    pytest puts its own handlers on the root logger while a test runs, so adding and removing them is turned
    off for the test: the fixture alone would run before pytest adds them.
    """
    root = logging.getLogger()
    handlers, add, remove = root.handlers[:], root.addHandler, root.removeHandler
    root.handlers.clear()
    root.addHandler = root.removeHandler = lambda handler: None
    yield root
    root.addHandler, root.removeHandler = add, remove
    root.handlers[:] = handlers


def test_the_request_log_is_shown_with_the_time_of_each_line(sat_wms_logger, bare_root, capsys):
    configure_logging()
    logging.getLogger("sat_wms.access").info("GET http://host/48h/ 200 12ms")
    line = capsys.readouterr().err.strip()
    assert line.endswith("INFO sat_wms.access GET http://host/48h/ 200 12ms")
    assert line[:4].isdigit()
    assert line[10] == "T"
    assert line[19:25] == "+00:00" or line[19] == "Z"


def test_warnings_of_the_server_are_shown_too(sat_wms_logger, bare_root, capsys):
    configure_logging()
    logging.getLogger("sat_wms.rendering").warning("File not found, skipping: x")
    assert "WARNING sat_wms.rendering File not found" in capsys.readouterr().err


def test_setting_it_up_twice_does_not_show_lines_twice(sat_wms_logger, bare_root, capsys):
    configure_logging()
    configure_logging()
    logging.getLogger("sat_wms.access").info("once")
    assert capsys.readouterr().err.count("once") == 1


def test_the_level_can_be_configured(sat_wms_logger, bare_root, capsys):
    from sat_wms.config import config
    with config.set(log_level="warning"):
        configure_logging()
    logging.getLogger("sat_wms.access").info("quiet")
    logging.getLogger("sat_wms.access").warning("loud")
    err = capsys.readouterr().err
    assert "quiet" not in err
    assert "loud" in err


def test_logging_that_is_already_set_up_for_the_server_is_left_alone(sat_wms_logger, bare_root):
    own = logging.NullHandler()
    sat_wms_logger.addHandler(own)
    sat_wms_logger.setLevel(logging.ERROR)
    configure_logging()
    assert sat_wms_logger.handlers == [own]
    assert sat_wms_logger.level == logging.ERROR


def test_logging_that_is_set_up_at_the_root_is_left_alone(sat_wms_logger, bare_root):
    bare_root.handlers.append(logging.NullHandler())
    configure_logging()
    assert sat_wms_logger.handlers == []


def test_the_app_sets_logging_up_when_it_starts(sat_wms_logger, bare_root, local_mda):
    from fastapi.testclient import TestClient

    from sat_wms.app import app
    from sat_wms.config import config
    with config.set(database_url="data/test_data.csv"), TestClient(app):
        assert sat_wms_logger.handlers
