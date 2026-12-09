import asyncio
import binascii
import contextlib
import copy
import datetime
import email.utils
import gzip
import hashlib
import http
import itertools
import logging
import os
import pickle
import re
import shutil
import socket
import tempfile
import typing
import unittest
import unittest.mock
import urllib.parse
import warnings
from io import BytesIO

from tornado import gen, locale
from tornado.concurrent import Future
from tornado.escape import (
    json_decode,
    native_str,
    recursive_unicode,
    to_basestring,
    to_unicode,
    utf8,
)
from tornado.httpclient import HTTPClientError
from tornado.httputil import (
    HTTPHeaders,
    HTTPServerRequest,
    RequestStartLine,
    format_timestamp,
)
from tornado.iostream import IOStream
from tornado.locks import Event
from tornado.log import app_log, gen_log
from tornado.simple_httpclient import SimpleAsyncHTTPClient
from tornado.template import DictLoader
from tornado.test.util import (
    AsyncHTTPTestCase,
    AsyncTestCase,
    TestCase,
    assert_memory_budget,
    ignore_deprecation,
    skipNotCPython,
)
from tornado.testing import ExpectLog, gen_test, setup_with_context_manager
from tornado.util import ObjectDict, unicode_type
from tornado.web import (
    Application,
    ErrorHandler,
    Finish,
    GZipContentEncoding,
    HTTPError,
    MissingArgumentError,
)
from tornado.web import RedirectHandler as WebRedirectHandler
from tornado.web import (
    RequestHandler,
    StaticFileHandler,
    UIModule,
    _create_signature_v1,
    _create_signature_v2,
    addslash,
    authenticated,
    create_signed_value,
    decode_signed_value,
    get_signature_key_version,
    removeslash,
    stream_request_body,
    url,
)


def relpath(*a):
    return os.path.join(os.path.dirname(__file__), *a)


class WebTestCase(AsyncHTTPTestCase):
    """Base class for web tests that also supports WSGI mode.

    Override get_handlers and get_app_kwargs instead of get_app.
    This class is deprecated since WSGI mode is no longer supported.
    """

    def get_app(self):
        self.app = Application(self.get_handlers(), **self.get_app_kwargs())
        return self.app

    def get_handlers(self):
        raise NotImplementedError()

    def get_app_kwargs(self):
        return {}


class SimpleHandlerTestCase(WebTestCase):
    """Simplified base class for tests that work with a single handler class.

    To use, define a nested class named ``Handler``.
    """

    Handler = None

    def get_handlers(self):
        return [("/", self.Handler)]


class HelloHandler(RequestHandler):
    def get(self):
        self.write("hello")


class CookieTestRequestHandler(RequestHandler):
    # stub out enough methods to make the signed_cookie functions work
    def __init__(self, cookie_secret="0123456789", key_version=None):
        # don't call super.__init__
        self._cookies: dict[str, bytes] = {}
        if key_version is None:
            self.application = ObjectDict(  # type: ignore
                settings=dict(cookie_secret=cookie_secret)
            )
        else:
            self.application = ObjectDict(  # type: ignore
                settings=dict(cookie_secret=cookie_secret, key_version=key_version)
            )

    def get_cookie(self, name) -> str | None:  # type: ignore[override]
        return to_unicode(self._cookies.get(name))

    def set_cookie(self, name, value, expires_days=None):  # type: ignore[override]
        self._cookies[name] = value


# See SignedValueTest below for more.
class SecureCookieV1Test(TestCase):
    def setUp(self) -> None:
        super().setUp()
        setup_with_context_manager(self, ignore_deprecation())

    def test_round_trip(self):
        handler = CookieTestRequestHandler()
        handler.set_signed_cookie("foo", b"bar", version=1)
        self.assertEqual(handler.get_signed_cookie("foo", min_version=1), b"bar")

    def test_cookie_tampering_future_timestamp(self):
        handler = CookieTestRequestHandler()
