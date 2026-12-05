#!/usr/bin/env python3

# Allow direct execution
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import contextlib
import copy
import io
import random
import ssl

from yt_dlp.cookies import YoutubeDLCookieJar
from yt_dlp.dependencies import certifi
from yt_dlp.networking import Response
from yt_dlp.networking._helper import (
    InstanceStoreMixin,
    add_accept_encoding_header,
    get_redirect_method,
    make_socks_proxy_opts,
    ssl_load_certs,
)
from yt_dlp.networking.exceptions import (
    HTTPError,
    IncompleteRead,
)
from yt_dlp.socks import ProxyType
from yt_dlp.utils.networking import (
    HTTPHeaderDict,
    _should_strip_sensitive_headers,
    select_proxy,
)

TEST_DIR = os.path.dirname(os.path.abspath(__file__))


class TestNetworkingUtils:

    def test_select_proxy(self):
        proxies = {
            'all': 'socks5://example.com',
            'http': 'http://example.com:1080',
            'no': 'bypass.example.com,yt-dl.org',
        }

        assert select_proxy('https://example.com', proxies) == proxies['all']
        assert select_proxy('http://example.com', proxies) == proxies['http']
        assert select_proxy('http://bypass.example.com', proxies) is None
        assert select_proxy('https://yt-dl.org', proxies) is None

    @pytest.mark.parametrize('socks_proxy,expected', [
        ('socks5h://example.com', {
            'proxytype': ProxyType.SOCKS5,
            'addr': 'example.com',
            'port': 1080,
            'rdns': True,
            'username': None,
            'password': None,
        }),
        ('socks5://user:@example.com:5555', {
            'proxytype': ProxyType.SOCKS5,
            'addr': 'example.com',
            'port': 5555,
            'rdns': False,
            'username': 'user',
            'password': '',
        }),
        ('socks4://u%40ser+name:pa%20ss+word@127.0.0.1:1080', {
            'proxytype': ProxyType.SOCKS4,
            'addr': '127.0.0.1',
            'port': 1080,
            'rdns': False,
            'username': 'u@ser+name',
            'password': 'pa ss+word',
        }),
        ('socks4a://:pa%20ss@127.0.0.1', {
            'proxytype': ProxyType.SOCKS4A,
            'addr': '127.0.0.1',
            'port': 1080,
            'rdns': True,
            'username': '',
            'password': 'pa ss',
        }),
    ])
    def test_make_socks_proxy_opts(self, socks_proxy, expected):
        assert make_socks_proxy_opts(socks_proxy) == expected

    def test_make_socks_proxy_unknown(self):
        with pytest.raises(ValueError, match='Unknown SOCKS proxy version: socks'):
            make_socks_proxy_opts('socks://127.0.0.1')

    @pytest.mark.skipif(not certifi, reason='certifi is not installed')
    def test_load_certifi(self):
        context_certifi = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context_certifi.load_verify_locations(cafile=certifi.where())
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ssl_load_certs(context, use_certifi=True)
        assert context.get_ca_certs() == context_certifi.get_ca_certs()

        context_default = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context_default.load_default_certs()
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ssl_load_certs(context, use_certifi=False)
        assert context.get_ca_certs() == context_default.get_ca_certs()

        if context_default.get_ca_certs() == context_certifi.get_ca_certs():
            pytest.skip('System uses certifi as default. The test is not valid')

    @pytest.mark.parametrize('method,status,expected', [
        ('GET', 303, 'GET'),
        ('HEAD', 303, 'HEAD'),
        ('PUT', 303, 'GET'),
        ('POST', 301, 'GET'),
        ('HEAD', 301, 'HEAD'),
        ('POST', 302, 'GET'),
        ('HEAD', 302, 'HEAD'),
        ('PUT', 302, 'PUT'),
        ('POST', 308, 'POST'),
        ('POST', 307, 'POST'),
        ('HEAD', 308, 'HEAD'),
        ('HEAD', 307, 'HEAD'),
    ])
    def test_get_redirect_method(self, method, status, expected):
        assert get_redirect_method(method, status) == expected

    @pytest.mark.parametrize('headers,supported_encodings,expected', [
        ({'Accept-Encoding': 'br'}, ['gzip', 'br'], {'Accept-Encoding': 'br'}),
        ({}, ['gzip', 'br'], {'Accept-Encoding': 'gzip, br'}),
        ({'Content-type': 'application/json'}, [], {'Content-type': 'application/json', 'Accept-Encoding': 'identity'}),
    ])
    def test_add_accept_encoding_header(self, headers, supported_encodings, expected):
        headers = HTTPHeaderDict(headers)
        add_accept_encoding_header(headers, supported_encodings)
        assert headers == HTTPHeaderDict(expected)

    @pytest.mark.parametrize('old_url,new_url', [
        ('https://example.com/', 'https://github.com/'),
        ('https://example.com/', 'https://www.example.com/'),
        ('https://www.example.com/', 'https://example.com/'),
        ('https://www.example.com/', 'https://other.example.com/'),
        ('https://example.com/', 'https://example.com:999/'),
        ('https://example.com:999/', 'https://example.com:443/'),
        ('https://example.com:999/', 'https://example.com/'),
        ('https://example.com/', 'http://example.com/'),  # https -> http downgrade
    ])
    def test_should_strip_sensitive_headers(self, old_url, new_url):
        assert _should_strip_sensitive_headers(old_url, new_url)

    @pytest.mark.parametrize('old_url,new_url', [
        ('https://example.com/', 'https://example.com/path'),
        ('https://example.com:443/', 'https://example.com/'),
        ('https://example.com/', 'https://example.com:443/'),
        ('http://example.com:80/', 'http://example.com/'),
        ('http://example.com/', 'http://example.com:80/'),
        ('http://example.com/', 'https://example.com/'),  # http -> https upgrade
    ])
    def test_should_not_strip_sensitive_headers(self, old_url, new_url):
        assert not _should_strip_sensitive_headers(old_url, new_url)


class TestInstanceStoreMixin:

    class FakeInstanceStoreMixin(InstanceStoreMixin):
        def _create_instance(self, **kwargs):
            return random.randint(0, 1000000)

        def _close_instance(self, instance):
            pass

    def test_mixin(self):
        mixin = self.FakeInstanceStoreMixin()
        assert mixin._get_instance(d={'a': 1, 'b': 2, 'c': {'d', 4}}) == mixin._get_instance(d={'a': 1, 'b': 2, 'c': {'d', 4}})

        assert mixin._get_instance(d={'a': 1, 'b': 2, 'c': {'e', 4}}) != mixin._get_instance(d={'a': 1, 'b': 2, 'c': {'d', 4}})

        assert mixin._get_instance(d={'a': 1, 'b': 2, 'c': {'d', 4}} != mixin._get_instance(d={'a': 1, 'b': 2, 'g': {'d', 4}}))

        assert mixin._get_instance(d={'a': 1}, e=[1, 2, 3]) == mixin._get_instance(d={'a': 1}, e=[1, 2, 3])

        assert mixin._get_instance(d={'a': 1}, e=[1, 2, 3]) != mixin._get_instance(d={'a': 1}, e=[1, 2, 3, 4])

        cookiejar = YoutubeDLCookieJar()
        assert mixin._get_instance(b=[1, 2], c=cookiejar) == mixin._get_instance(b=[1, 2], c=cookiejar)

        assert mixin._get_instance(b=[1, 2], c=cookiejar) != mixin._get_instance(b=[1, 2], c=YoutubeDLCookieJar())

        # Different order
        assert mixin._get_instance(c=cookiejar, b=[1, 2]) == mixin._get_instance(b=[1, 2], c=cookiejar)

        m = mixin._get_instance(t=1234)
        assert mixin._get_instance(t=1234) == m
        mixin._clear_instances()
        assert mixin._get_instance(t=1234) != m


class TestNetworkingExceptions:

    @staticmethod
    def create_response(status):
        return Response(fp=io.BytesIO(b'test'), url='http://example.com', headers={'tesT': 'test'}, status=status)

    def test_http_error(self):

        response = self.create_response(403)
        error = HTTPError(response)

        assert error.status == 403
        assert str(error) == error.msg == 'HTTP Error 403: Forbidden'
        assert error.reason == response.reason
        assert error.response is response

        data = error.response.read()
        assert data == b'test'
        assert repr(error) == '<HTTPError 403: Forbidden>'

    def test_redirect_http_error(self):
        response = self.create_response(301)
        error = HTTPError(response, redirect_loop=True)
        assert str(error) == error.msg == 'HTTP Error 301: Moved Permanently (redirect loop detected)'
        assert error.reason == 'Moved Permanently'

    def test_incomplete_read_error(self):
        error = IncompleteRead(4, 3, cause='test')
        assert isinstance(error, IncompleteRead)
        assert repr(error) == '<IncompleteRead: 4 bytes read, 3 more expected>'
        assert str(error) == error.msg == '4 bytes read, 3 more expected'
        assert error.partial == 4
        assert error.expected == 3
        assert error.cause == 'test'

        error = IncompleteRead(3)
        assert repr(error) == '<IncompleteRead: 3 bytes read>'
        assert str(error) == '3 bytes read'


class TestHTTPHeaderNames:
    @pytest.mark.parametrize('name', [b'Authorization', b'Proxy-Authorization', 1, None])
    @pytest.mark.parametrize('operation', [
        'constructor', 'assignment', 'update', 'pairs', 'setdefault', 'union', 'fromkeys',
    ])
    def test_reject_non_string_names(self, name, operation):
        headers = HTTPHeaderDict({'Authorization': 'Bearer synthetic'})
        with pytest.raises(TypeError, match='HTTP header names must be strings'):
            if operation == 'constructor':
                HTTPHeaderDict({'Authorization': 'Bearer synthetic', name: 'invalid'})
            elif operation == 'assignment':
                headers[name] = 'invalid'
            elif operation == 'update':
                headers.update({name: 'invalid'})
            elif operation == 'pairs':
                headers.update([(name, 'invalid')])
            elif operation == 'setdefault':
                headers.setdefault(name, 'invalid')
            elif operation == 'fromkeys':
                HTTPHeaderDict.fromkeys([name], 'invalid')
            else:
                headers |= {name: 'invalid'}
        assert headers == {'Authorization': 'Bearer synthetic'}

    @pytest.mark.parametrize('copier', [HTTPHeaderDict, lambda h: h.copy(), copy.copy, copy.deepcopy])
    def test_string_names_and_copies(self, copier):
        headers = copier(HTTPHeaderDict({'aUtHoRiZaTiOn': b' synthetic ', 'X-Test': 3}))
        headers.update({'AUTHORIZATION': 'replacement'})
        assert headers == {'Authorization': 'replacement', 'X-Test': '3'}
        assert headers.sensitive() == {'AUTHORIZATION': 'replacement', 'X-Test': '3'}
        with pytest.raises(TypeError, match='HTTP header names must be strings'):
            headers[b'Authorization'] = 'invalid'

    @pytest.mark.parametrize('operation', ['constructor', 'setdefault'])
    def test_string_subclass_uses_string_normalization(self, operation):
        class HeaderName(str):
            def title(self):
                return b'Authorization'

            def __str__(self):
                return 'X-Other'

        key = HeaderName('aUtHoRiZaTiOn')
        headers = HTTPHeaderDict({key: 'synthetic'}) if operation == 'constructor' else HTTPHeaderDict()
        if operation == 'setdefault':
            headers.setdefault(key, 'synthetic')
        assert headers == {'Authorization': 'synthetic'}
        assert all(type(name) is str for name in headers)
        assert all(type(name) is str for name in headers.sensitive())

    def test_string_subclass_key_operations_are_consistent(self):
        class HeaderName(str):
            def title(self):
                return b'Authorization'

            def __str__(self):
                return 'X-Other'

        key = HeaderName('aUtHoRiZaTiOn')
        headers = HTTPHeaderDict.fromkeys([key], 'synthetic')
        assert key in headers
        assert headers[key] == 'synthetic'
        assert headers.get(key) == 'synthetic'
        assert headers.setdefault(key, 'replacement') == 'synthetic'

        for copied in (HTTPHeaderDict(headers), headers.copy(), copy.copy(headers), copy.deepcopy(headers)):
            copied.update({key: 'replacement'})
            assert copied[key] == 'replacement'
            assert copied.pop(key) == 'replacement'
            assert 'Authorization' not in copied

        headers[key] = 'replacement'
        del headers[key]
        assert 'Authorization' not in headers

    @pytest.mark.parametrize('operation', ['constructor', 'mutation', 'update', 'copy', 'handler-default', 'deprecated'])
    @pytest.mark.parametrize('name', [b'Authorization', b'Proxy-Authorization'])
    def test_request_boundaries(self, operation, name):
        import urllib.request
        from unittest.mock import patch

        from test.helper import FakeYDL
        from yt_dlp.networking import Request
        from yt_dlp.networking._urllib import UrllibRH

        headers = {name: 'Bearer synthetic'}
        warning = (
            pytest.warns(DeprecationWarning, match=r'Passing a urllib\.request\.Request object to YoutubeDL\.urlopen')
            if operation == 'deprecated' else contextlib.nullcontext())
        with patch('socket.socket.connect') as connect, warning:
            with pytest.raises(TypeError, match='HTTP header names must be strings'):
                if operation == 'constructor':
                    Request('http://127.0.0.1/', headers=headers)
                elif operation == 'handler-default':
                    with UrllibRH(logger=None, headers=headers) as handler:
                        handler.send(Request('http://127.0.0.1/'))
                elif operation == 'deprecated':
                    FakeYDL().urlopen(urllib.request.Request('http://127.0.0.1/', headers=headers))
                else:
                    request = Request('http://127.0.0.1/', headers={'Authorization': 'synthetic'})
                    if operation == 'mutation':
                        request.headers[name] = 'Bearer synthetic'
                    elif operation == 'update':
                        request.update(headers=headers)
                    else:
                        request.copy().headers.update(headers)
            connect.assert_not_called()
