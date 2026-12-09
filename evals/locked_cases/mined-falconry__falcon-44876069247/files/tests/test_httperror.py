import datetime
import http
import json
import wsgiref.validate
import xml.etree.ElementTree as et

import pytest

import falcon
from falcon.constants import MEDIA_JSON
from falcon.constants import MEDIA_XML
from falcon.constants import MEDIA_YAML
from falcon.media import BaseHandler
import falcon.testing as testing
from falcon.util.deprecation import DeprecatedWarning


@pytest.fixture(scope='session')
def yaml():
    return pytest.importorskip('yaml')


@pytest.fixture
def client(asgi, util):
    app = util.create_app(asgi)

    resource = FaultyResource()
    app.add_route('/fail', resource)

    return testing.TestClient(app)


@pytest.fixture(
    params=[
        pytest.param(True, id='with_xml'),
        pytest.param(False, id='without_xml'),
        pytest.param(None, id='default_xml'),
    ]
)
def enable_xml(request):
    def go(app):
        if request.param is not None:
            app.resp_options.xml_error_serialization = request.param
        return request.param is not False

    return go


class FaultyResource:
    def on_get(self, req, resp):
        status = req.get_header('X-Error-Status')
        title = req.get_header('X-Error-Title')
        description = req.get_header('X-Error-Description')
        code = 10042

        status_type = req.get_header('X-Error-Status-Type')
        if status_type:
            assert status

        if status_type == 'int':
            status = int(status)
        elif status_type == 'bytes':
            status = status.encode()
        elif status_type == 'HTTPStatus':
            status = http.HTTPStatus(int(status))
        elif status_type == 'str':
            pass
        elif status_type is not None:
            pytest.fail(f'status_type {status_type} not recognized')

        raise falcon.HTTPError(status, title=title, description=description, code=code)

    def on_post(self, req, resp):
        raise falcon.HTTPForbidden(
            title='Request denied',
            description='You do not have write permissions for this queue.',
            href='http://example.com/api/rbac',
        )

    def on_put(self, req, resp):
        raise falcon.HTTPError(
            falcon.HTTP_792,
            title='Internet crashed',
            description='Catastrophic weather event due to climate change.',
            href='http://example.com/api/climate',
            href_text='Drill baby drill!',
            code=8733224,
        )

    def on_patch(self, req, resp):
        raise falcon.HTTPError(falcon.HTTP_400)


class UnicodeFaultyResource:
    def __init__(self):
        self.called = False

    def on_get(self, req, resp):
        self.called = True
        raise falcon.HTTPError(
            792,  # NOTE(kgriffs): Test that an int is acceptable even for 7xx codes
            title='Internet \xe7rashed!',
            description='\xc7atastrophic weather event',
            href='http://example.com/api/\xe7limate',
            href_text='Drill b\xe1by drill!',
        )


class MiscErrorsResource:
    def __init__(self, exception, needs_title):
        self.needs_title = needs_title
        self._exception = exception

    def on_get(self, req, resp):
        if self.needs_title:
            raise self._exception(
                title='Excuse Us', description='Something went boink!'
            )
        else:
            raise self._exception(title='Something went boink!')


class UnauthorizedResource:
    def on_get(self, req, resp):
        raise falcon.HTTPUnauthorized(
            title='Authentication Required',
            description='Missing or invalid authorization.',
            challenges=['Basic realm="simple"'],
        )

    def on_post(self, req, resp):
        raise falcon.HTTPUnauthorized(
            title='Authentication Required',
            description='Missing or invalid authorization.',
            challenges=['Newauth realm="apps"', 'Basic realm="simple"'],
        )

    def on_put(self, req, resp):
        raise falcon.HTTPUnauthorized(
