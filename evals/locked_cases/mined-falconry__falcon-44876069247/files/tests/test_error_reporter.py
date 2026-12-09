import io

import pytest

import falcon
import falcon.testing


class ErrorReporter:
    def __init__(self, client):
        self.client = client
        self.log = []

    def report(self, req, ex, params, handled):
        self.log.append((type(ex), handled))


def _error_handler(asgi, handler):
    if not asgi:
        return handler

    async def handler_async(req, resp, ex, params):
        handler(req, resp, ex, params)

    return handler_async


@pytest.fixture()
def reporter(asgi, util):
    class InternetPageMiddleware:
        def process_request(self, req, resp):
            if req.path == '/last-page':
                raise falcon.HTTPStatus(falcon.HTTP_797)

        async def process_request_async(self, req, resp):
            self.process_request(req, resp)

    class Inverse:
        def on_get(self, req, resp, number):
            resp.media = {'result': 1 / number}

    class InverseAsync:
        async def on_get(self, req, resp, number):
            resp.media = {'result': 1 / number}

    resource_type = (
        falcon.testing.SimpleTestResourceAsync
        if asgi
        else falcon.testing.SimpleTestResource
    )

    app = util.create_app(asgi)
    app.add_middleware(InternetPageMiddleware())
    app.add_route('/inverse/{number:float}', InverseAsync() if asgi else Inverse())
    app.add_route('/resource', resource_type(json={'message': 'Hello'}))
    client = falcon.testing.TestClient(app)

    error_reporter = ErrorReporter(client)
    app.set_error_reporter(error_reporter.report)

    return error_reporter


@pytest.fixture()
def client(reporter):
    return reporter.client


@pytest.fixture()
def wsgierrors():
    # NOTE(vytas): Falcon does not log the exceptions it bubbles up to the app
    #   server; this stream is used to check what the framework logged itself.
    #   (wsgierrors is unused with ASGI, but passing it is harmless.)
    return io.StringIO()


def test_report_none(client, reporter):
    resp = client.get('/resource')
    assert resp.status_code == 200
    assert reporter.log == []


def test_report_404(client, reporter):
    resp = client.get('/404')
    assert resp.status_code == 404
    assert reporter.log == [(falcon.HTTPRouteNotFound, True)]


def test_report_http_status(client, reporter):
    resp = client.get('/last-page')
    assert resp.status == '797 This is the last page of the Internet. Go back'
    assert reporter.log == [(falcon.HTTPStatus, True)]


def test_handler_not_found(client, reporter):
    # NOTE(vytas): Normally, there is no straightforward way to remove the
    #   default Exception handler, so we have to operate on a private variable.
    client.app._error_handlers.pop(Exception)

    with pytest.raises(ZeroDivisionError):
        client.get('/inverse/0.0')

    assert reporter.log == [(ZeroDivisionError, False)]


def test_handler_reraises(asgi, client, reporter):
    def bubble_up(req, resp, ex, params):
        raise

    client.app.add_error_handler(Exception, _error_handler(asgi, bubble_up))

    with pytest.raises(ZeroDivisionError):
        client.get('/inverse/0.0')

    assert reporter.log == [(ZeroDivisionError, False)]


def test_handler_reraises_http_error(asgi, client, reporter):
    def bubble_up(req, resp, ex, params):
        raise

    client.app.add_error_handler(falcon.HTTPError, _error_handler(asgi, bubble_up))

    resp = client.get('/404')
    assert resp.status_code == 404
    assert reporter.log == [(falcon.HTTPRouteNotFound, True)]


@pytest.mark.filterwarnings('ignore:Unknown REQUEST_METHOD')
def test_handler_reraises_serializer_raises(asgi, client, reporter):
    def bubble_up(req, resp, ex, params):
        raise

    def serialize_error(req, resp, exception):
        resp.media = {'inverse_client_code': 1.0 / (exception.status_code - 400)}

    client.app.add_error_handler(falcon.HTTPError, _error_handler(asgi, bubble_up))
    client.app.set_error_serializer(serialize_error)

    with pytest.raises(ZeroDivisionError):
      