import os
import subprocess
from collections import namedtuple
from contextlib import contextmanager
from unittest.mock import patch
from urllib.parse import urlparse

import freezegun
import pytest
import sqlalchemy
from flask import current_app, has_app_context
from flask.globals import _cv_app
from sqlalchemy import delete, text

from app import create_app, db, reset_memos
from app.authentication.auth import requires_admin_auth, requires_no_auth
from app.dao.provider_details_dao import get_provider_details_by_identifier
from app.notify_api_flask_app import NotifyApiFlaskApp
from tests.routes import test_admin_auth_blueprint, test_no_auth_blueprint

# Freezegun has a negative interaction with prompt_toolkit that ends up suppressing text written on the prompt of ipdb
# so let's ignore that module
# https://stackoverflow.com/questions/71584885/ipdb-stops-showing-prompt-text-after-carriage-return
# https://github.com/spulec/freezegun/pull/481
freezegun.configure(extend_ignore_list=["prompt_toolkit"])


@pytest.fixture(scope="session")
def notify_api():
    app = NotifyApiFlaskApp("test")
    create_app(app)

    # Attach some routes that can be used as helpers for specific tests.
    test_no_auth_blueprint.before_request(requires_no_auth)
    app.register_blueprint(test_no_auth_blueprint, url_prefix="/test")
    test_admin_auth_blueprint.before_request(requires_admin_auth)
    app.register_blueprint(test_admin_auth_blueprint, url_prefix="/admin-test")

    # deattach server-error error handlers - error_handler_spec looks like:
    # >  {'blueprint_name': {
    # >      status_code: [error_handlers],
    # >      None: { ExceptionClass: error_handler }
    # >  }}
    for error_handlers in app.error_handler_spec.values():
        error_handlers.pop(500, None)
        if None in error_handlers:
            error_handlers[None] = {
                exc_class: error_handler
                for exc_class, error_handler in error_handlers[None].items()
                if exc_class is not Exception
            }
            if error_handlers[None] == []:
                error_handlers.pop(None)

    return app


@pytest.fixture(scope="function")
def client(notify_api):
    with notify_api.test_request_context(), notify_api.test_client() as client:
        yield client


def create_test_db(database_uri):
    # get the
    db_uri_parts = database_uri.split("/")
    postgres_db_uri = "/".join(db_uri_parts[:-1] + ["postgres"])

    postgres_db = sqlalchemy.create_engine(postgres_db_uri, echo=False, client_encoding="utf8")
    try:
        with postgres_db.connect() as connection:
            connection.execution_options(isolation_level="AUTOCOMMIT")
            connection.execute(text(f"CREATE DATABASE {db_uri_parts[-1]}"))
    except sqlalchemy.exc.ProgrammingError:
        # database "test_notification_api_master" already exists
        pass
    finally:
        postgres_db.dispose()


@pytest.fixture(scope="session")
def _setup_db(notify_api, worker_id):
    with notify_api.app_context():
        base_uri = current_app.config["SQLALCHEMY_DATABASE_URI"]
        # the path as used with urlparse has a leading slash
        db_name = f"/test_notification_api_{worker_id}"
        db_uri = urlparse(str(base_uri))._replace(path=db_name).geturl()

        # create a database for this worker thread -
        current_app.config["SQLALCHEMY_DATABASE_URI"] = db_uri
        current_app.config["SQLALCHEMY_BINDS"]["bulk"]["url"] = db_uri

        # get rid of the old SQLAlchemy instance because we can’t have multiple on the same app
        notify_api.extensions.pop("sqlalchemy")

        # reinitalise the db so it picks up on the new test database name
        db.init_app(notify_api)
        create_test_db(current_app.config["SQLALCHEMY_DATABASE_URI"])

        # Run this in a subprocess - alembic loads a lot of logging config that will otherwise splatter over our desired
        # app logging config and breaks pytest.caplog.
        result = subprocess.run(
            ["flask", "db", "upgrade"],
            env={
                **os.environ,
                "SQLALCHEMY_DATABASE_URI": current_app.config["SQLALCHEMY_DATABASE_URI"],
                "FLASK_APP": "application:application",
            },
            capture_output=True,
        )
        assert result.returncode == 0, result.stderr.decode()

        # now db is initialised, run cleanup on it to remove any artifacts from migrations (such as the notify service
        # and templates). Otherwise the very first test executed by a worker will be running on a different db setup to
        # other tests that run later.
        _clean_database()

    # drop out of the app context - we don't want to spend the whole test session inside an app context

    return db


@pytest.fixture(scope="function", autouse=True)
def notify_db_session(request, notify_api, _setup_db):
    """
    Enters an app context for the test and cleans up the database on teardown.
    """
    assert not has_app_context()
    notify_api.app_context().push()

    yield db.session

    _clean_database()
    reset_memos()

    # current context isn't *necessarily* the one we pushed (which is why we're not using the context manager
    # because such things upset it)
    _cv_app.get().pop()
    assert not has_app_context()


@pytest.fixture(scope="function", autouse=True)
def sms_providers(notify_db_session):
    # In production we randomly choose which provider to use based on their priority. To guarantee tests run the
    # same each time, make sure we always choose mmg. You'll need to override them in your tests if you wish to
    # do something different.
    get_provider_details_by_identifier("mmg").priority = 100
    get_provider_details_by_identifier("firetext").priority = 0


# if this is inappropriate for any particular test we could always add a mark to allow skipping this
@pytest.fixture(scope="function", autouse=True)
def commit_fixtures():
    """
    Commits any latent changes made to the db session by fixtures before the test runs.

    Relies on pytest_runtest_setup to ensure it runs late in the fixture order.
    """
    db.session.commit()


@pytest.fixture(scope="function")
def notify_app_no_context(notify_api):
    """
    Provides an test with an app-context-less environment. More than simply papering over notify_db_session's
    app context with an empty context it actually closes the app context that was used for fixture setup entirely
    and re-pushes a new app context before returning (if we simply omitted pushing any app context in
    notify_db_session, we'd prevent any use of fixtures to set up database state).

    Relies on pytest_runtest_setup to ensure it runs late in the fixture order.
    """
    assert has_app_context()

    for engine in db.engines.values():
        engine.dispose()

    _cv_app.get().pop()

    try:
        assert not has_app_context()

        yield

    finally:
        # attempt to leave things the way we found them, even if we think it's wrong
        notify_api.app_context().push()


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_setup(item):
    # suggest to pytest that commit_fixtures should be run (almost) last if present
    if "commit_fixtures" in item.fixturenames:
        item.fixturenames.remove("commit_fixtures")
        item.fixturenames.append("commit_fixtures")

    # suggest to pytest that notify_app_no_context should be run last if present - most fixtures
    # expect an app context to be present and we want to still be able to use such fixtures
    # with notify_app_no_context tests
    if "notify_app_no_context" in item.fixturenames:
        item.fixturenames.remove("notify_app_no_context")
        item.fixturenames.append("notify_app_no_context")


def _clean_database():
    # discard the state the sessions have been left in
    db.session.remove()
    db.session_bulk.remove()

    # delete the contents of the tables that aren't e.g. populated by the migrations
    for tbl in reversed(db.metadata.sorted_tables):
        if tbl.name not in [
            "provider_details",
            "key_types",
            "branding_type",
            "job_status",
            "provider_details_history",
            "template_process_type",
            "notifications_all_time_view",
            "notification_status_types",
            "organisation_types",
            "service_permission_types",
            "auth_type",
            "invite_status_type",
            "service_callback_type",
            "default_annual_allowance",
        ]:
            stmt = delete(tbl)
            db.session.execute(stmt)

    db.session.commit()


# based on https://github.com/sqlalchemy/sqlalchemy/issues/5709#issuecomment-729689097
@pytest.fixture(scope="function")
def notify_db_session_log(notify_db_session):
    queries = []

    def before_cursor_execute(conn, cursor, statement, parameters, context, executemany):
        queries.append(
            (
                statement,
                parameters,
                context,
                executemany,
            )
        )

    sqlalchemy.event.listen(sqlalchemy.engine.Engine, "before_cursor_execute", before_cursor_execute)
    try:
        yield queries
    finally:
        sqlalchemy.event.remove(sqlalchemy.engine.Engine, "before_cursor_execute", before_cursor_execute)


@pytest.fixture
def os_environ():
    """
    clear os.environ, and restore it after the test runs
    """
    # for use whenever you expect code to edit environment variables
    old_env = os.environ.copy()
    os.environ.clear()

    yield

    # clear afterwards in case anything extra was added to the environment during the test
    os.environ.clear()
    for k, v in old_env.items():
        os.environ[k] = v


@pytest.fixture(scope="session")
def hostnames(notify_api):
    api_url = notify_api.config["API_HOST_NAME"]
    admin_url = notify_api.config["ADMIN_BASE_URL"]
    template_preview_url = notify_api.config["TEMPLATE_PREVIEW_API_HOST"]

    return namedtuple("NotifyHostnames", ["api", "admin", "template_preview"])(
        api=api_url, admin=admin_url, template_preview=template_preview_url
    )


def pytest_generate_tests(metafunc):
    # Copied from https://gist.github.com/pfctdayelise/5719730
    idparametrize = metafunc.definition.get_closest_marker("idparametrize")
    if idparametrize:
        argnames, testdata = idparametrize.args
        ids, argvalues = zip(*sorted(testdata.items()), strict=True)
        metafunc.parametrize(argnames, argvalues, ids=ids)


@contextmanager
def set_config(app, name, value):
    old_val = app.config.get(name)
    app.config[name] = value
    try:
        yield
    finally:
        app.config[name] = old_val


@contextmanager
def set_config_values(app, dict):
    old_values = {}

    for key in dict:
        old_values[key] = app.config.get(key)
        app.config[key] = dict[key]

    try:
        yield
    finally:
        for key in dict:
            app.config[key] = old_values[key]


@contextmanager
def _with_message_group_id(task, value):
    with patch("notifications_utils.celery.NotifyTask.message_group_id", new=value, create=True):
        yield


class Matcher:
    def __init__(self, description, key):
        self.description = description
        self.key = key

    def __eq__(self, other):
        return self.key(other)

    def __repr__(self):
        return f"<Matcher: {self.description}>"
