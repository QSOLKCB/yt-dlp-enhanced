import abc
import base64
import contextlib
import functools
import json
import os
import random
import ssl
import threading
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler
from socketserver import ThreadingTCPServer

import pytest

from test.helper import http_server_port, verify_address_availability
from test.test_networking import TEST_DIR
from test.test_socks import IPv6ThreadingTCPServer
from yt_dlp.dependencies import urllib3
from yt_dlp.networking import Request
from yt_dlp.networking.exceptions import HTTPError, ProxyError, SSLError


class HTTPProxyAuthMixin:

    def proxy_auth_error(self):
        self.send_response(407)
        self.send_header('Proxy-Authenticate', 'Basic realm="test http proxy"')
        self.end_headers()
        return False

    def do_proxy_auth(self, username, password):
        if username is None and password is None:
            return True

        proxy_auth_header = self.headers.get('Proxy-Authorization', None)
        if proxy_auth_header is None:
            return self.proxy_auth_error()

        if not proxy_auth_header.startswith('Basic '):
            return self.proxy_auth_error()

        auth = proxy_auth_header[6:]

        try:
            auth_username, auth_password = base64.b64decode(auth).decode().split(':', 1)
        except Exception:
            return self.proxy_auth_error()

        if auth_username != (username or '') or auth_password != (password or ''):
            return self.proxy_auth_error()
        return True


class HTTPProxyHandler(BaseHTTPRequestHandler, HTTPProxyAuthMixin):
    def __init__(self, *args, proxy_info=None, username=None, password=None, request_handler=None, **kwargs):
        self.username = username
        self.password = password
        self.proxy_info = proxy_info
        super().__init__(*args, **kwargs)

    def do_GET(self):
        if not self.do_proxy_auth(self.username, self.password):
            self.server.close_request(self.request)
            return
        if self.path.endswith('/proxy_info'):
            payload = json.dumps(self.proxy_info or {
                'client_address': self.client_address,
                'connect': False,
                'connect_host': None,
                'connect_port': None,
                'headers': dict(self.headers),
                'path': self.path,
                'proxy': ':'.join(str(y) for y in self.connection.getsockname()),
            })
            self.send_response(200)
            self.send_header('Content-Type', 'application/json; charset=utf-8')
            self.send_header('Content-Length', str(len(payload)))
            self.end_headers()
            self.wfile.write(payload.encode())
        else:
            self.send_response(404)
            self.end_headers()

        self.server.close_request(self.request)

    def finish(self):
        try:
            super().finish()
        finally:
            self.server.close_request(self.request)


if urllib3:
    import urllib3.util.ssltransport

    class SSLTransport(urllib3.util.ssltransport.SSLTransport):
        """
        Modified version of urllib3 SSLTransport to support server side SSL

        This allows us to chain multiple TLS connections.
        """

        def __init__(self, socket, ssl_context, server_hostname=None, suppress_ragged_eofs=True, server_side=False):
            self.incoming = ssl.MemoryBIO()
            self.outgoing = ssl.MemoryBIO()

            self.suppress_ragged_eofs = suppress_ragged_eofs
            self.socket = socket

            self.sslobj = ssl_context.wrap_bio(
                self.incoming,
                self.outgoing,
                server_hostname=server_hostname,
                server_side=server_side,
            )
            self._ssl_io_loop(self.sslobj.do_handshake)

        @property
        def _io_refs(self):
            return self.socket._io_refs

        @_io_refs.setter
        def _io_refs(self, value):
            self.socket._io_refs = value

        def shutdown(self, *args, **kwargs):
            self.socket.shutdown(*args, **kwargs)
else:
    SSLTransport = None


class HTTPSProxyHandler(HTTPProxyHandler):
    def __init__(self, request, *args, **kwargs):
        certfn = os.path.join(TEST_DIR, 'testcert.pem')
        sslctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        sslctx.load_cert_chain(certfn, None)
        if isinstance(request, ssl.SSLSocket):
            request = SSLTransport(request, ssl_context=sslctx, server_side=True)
        else:
            request = sslctx.wrap_socket(request, server_side=True)
        try:
            super().__init__(request, *args, **kwargs)
        except Exception:
            request.close()
            raise


class HTTPConnectProxyHandler(BaseHTTPRequestHandler, HTTPProxyAuthMixin):
    protocol_version = 'HTTP/1.1'
    default_request_version = 'HTTP/1.1'

    def __init__(self, *args, username=None, password=None, request_handler=None, **kwargs):
        self.username = username
        self.password = password
        self.request_handler = request_handler
        super().__init__(*args, **kwargs)

    def do_CONNECT(self):
        if not self.do_proxy_auth(self.username, self.password):
            self.server.close_request(self.request)
            return
        self.send_response(200)
        self.end_headers()
        proxy_info = {
            'client_address': self.client_address,
            'connect': True,
            'connect_host': self.path.split(':')[0],
            'connect_port': int(self.path.split(':')[1]),
            'headers': dict(self.headers),
            'path': self.path,
            'proxy': ':'.join(str(y) for y in self.connection.getsockname()),
        }
        self.request_handler(self.request, self.client_address, self.server, proxy_info=proxy_info)
        self.server.close_request(self.request)

    def finish(self):
        try:
            super().finish()
        finally:
            self.server.close_request(self.request)


class HTTPSConnectProxyHandler(HTTPConnectProxyHandler):
    def __init__(self, request, *args, **kwargs):
        certfn = os.path.join(TEST_DIR, 'testcert.pem')
        sslctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        sslctx.load_cert_chain(certfn, None)
        request = sslctx.wrap_socket(request, server_side=True)
        self._original_request = request
        try:
            super().__init__(request, *args, **kwargs)
        except Exception:
            request.close()
            raise

    def do_CONNECT(self):
        super().do_CONNECT()
        self.server.close_request(self._original_request)


class ProxyRedirectRequestHandler(HTTPProxyHandler):
    def __init__(self, *args, label, request_log, redirects, request_handler=None, **kwargs):
        self.label = label
        self.request_log = request_log
        self.redirects = redirects
        self.request_handler = request_handler
        super().__init__(*args, **kwargs)

    def log_message(self, *args):
        pass

    def do_GET(self):
        path = urllib.parse.urlsplit(self.path).path
        self.request_log.append({
            'listener': self.label,
            'path': path,
            'proxy_auth': self.headers.get('Proxy-Authorization'),
            'connect_auth': (self.proxy_info or {}).get('headers', {}).get('Proxy-Authorization'),
            'connect': bool(self.proxy_info),
            'authorization': self.headers.get('Authorization'),
            'cookie': self.headers.get('Cookie'),
            'x_stateful': self.headers.get('X-Stateful'),
        })
        status, location = self.redirects.get(path, (200, None))
        self.send_response(status)
        if location:
            self.send_header('Location', location)
        self.send_header('Content-Length', '0')
        self.send_header('Connection', 'close')
        self.end_headers()
        self.close_connection = True


class HTTPSProxyRedirectRequestHandler(HTTPSProxyHandler, ProxyRedirectRequestHandler):
    pass


class RedirectProxyHandler(ProxyRedirectRequestHandler):
    # Serve HTTP directly, and use the existing synthetic TLS tunnel for HTTPS.
    protocol_version = default_request_version = 'HTTP/1.1'

    def do_CONNECT(self):
        self.close_connection = True
        return HTTPConnectProxyHandler.do_CONNECT(self)


@pytest.fixture(scope='module')
def redirect_proxy_servers():
    request_log, redirects, origins, proxies = [], {}, {}, {}
    with contextlib.ExitStack() as stack:
        monkeypatch = stack.enter_context(pytest.MonkeyPatch.context())
        # Keep the real explicit `no` matching, independently of host system settings.
        monkeypatch.setattr(urllib.request, 'proxy_bypass', lambda _: False)
        for scheme, server_class in (
            ('http', ProxyRedirectRequestHandler), ('https', HTTPSProxyRedirectRequestHandler),
        ):
            origins[scheme] = stack.enter_context(proxy_server(
                server_class, None, label='direct', request_log=request_log, redirects=redirects))
        for name in ('a', 'b'):
            tunnel_handler = functools.partial(
                HTTPSProxyRedirectRequestHandler, label=name, request_log=request_log, redirects=redirects)
            proxies[name] = stack.enter_context(proxy_server(
                RedirectProxyHandler, tunnel_handler, label=name, request_log=request_log, redirects=redirects))
        yield request_log, redirects, origins, proxies


@contextlib.contextmanager
def proxy_server(proxy_server_class, request_handler, bind_ip=None, **proxy_server_kwargs):
    server = server_thread = None
    try:
        bind_address = bind_ip or '127.0.0.1'
        server_type = ThreadingTCPServer if '.' in bind_address else IPv6ThreadingTCPServer
        server = server_type(
            (bind_address, 0), functools.partial(proxy_server_class, request_handler=request_handler, **proxy_server_kwargs))
        server_port = http_server_port(server)
        server_thread = threading.Thread(target=server.serve_forever)
        server_thread.daemon = True
        server_thread.start()
        if '.' not in bind_address:
            yield f'[{bind_address}]:{server_port}'
        else:
            yield f'{bind_address}:{server_port}'
    finally:
        server.shutdown()
        server.server_close()
        server_thread.join(2.0)


class HTTPProxyTestContext(abc.ABC):
    REQUEST_HANDLER_CLASS = None
    REQUEST_PROTO = None

    def http_server(self, server_class, *args, **kwargs):
        return proxy_server(server_class, self.REQUEST_HANDLER_CLASS, *args, **kwargs)

    @abc.abstractmethod
    def proxy_info_request(self, handler, target_domain=None, target_port=None, **req_kwargs) -> dict:
        """return a dict of proxy_info"""


class HTTPProxyHTTPTestContext(HTTPProxyTestContext):
    # Standard HTTP Proxy for http requests
    REQUEST_HANDLER_CLASS = HTTPProxyHandler
    REQUEST_PROTO = 'http'

    def proxy_info_request(self, handler, target_domain=None, target_port=None, **req_kwargs):
        request = Request(f'http://{target_domain or "127.0.0.1"}:{target_port or "40000"}/proxy_info', **req_kwargs)
        handler.validate(request)
        return json.loads(handler.send(request).read().decode())


class HTTPProxyHTTPSTestContext(HTTPProxyTestContext):
    # HTTP Connect proxy, for https requests
    REQUEST_HANDLER_CLASS = HTTPSProxyHandler
    REQUEST_PROTO = 'https'

    def proxy_info_request(self, handler, target_domain=None, target_port=None, **req_kwargs):
        request = Request(f'https://{target_domain or "127.0.0.1"}:{target_port or "40000"}/proxy_info', **req_kwargs)
        handler.validate(request)
        return json.loads(handler.send(request).read().decode())


CTX_MAP = {
    'http': HTTPProxyHTTPTestContext,
    'https': HTTPProxyHTTPSTestContext,
}


@pytest.fixture(scope='module')
def ctx(request):
    return CTX_MAP[request.param]()


@pytest.mark.parametrize(
    'handler', ['Urllib', 'Requests', 'CurlCFFI'], indirect=True)
@pytest.mark.handler_flaky('CurlCFFI', reason='segfaults')
@pytest.mark.parametrize('ctx', ['http'], indirect=True)  # pure http proxy can only support http
class TestHTTPProxy:
    def test_http_no_auth(self, handler, ctx):
        with ctx.http_server(HTTPProxyHandler) as server_address:
            with handler(proxies={ctx.REQUEST_PROTO: f'http://{server_address}'}) as rh:
                proxy_info = ctx.proxy_info_request(rh)
                assert proxy_info['proxy'] == server_address
                assert proxy_info['connect'] is False
                assert 'Proxy-Authorization' not in proxy_info['headers']

    def test_http_auth(self, handler, ctx):
        with ctx.http_server(HTTPProxyHandler, username='test', password='test') as server_address:
            with handler(proxies={ctx.REQUEST_PROTO: f'http://test:test@{server_address}'}) as rh:
                proxy_info = ctx.proxy_info_request(rh)
                assert proxy_info['proxy'] == server_address
                assert 'Proxy-Authorization' in proxy_info['headers']

    def test_http_bad_auth(self, handler, ctx):
        with ctx.http_server(HTTPProxyHandler, username='test', password='test') as server_address:
            with handler(proxies={ctx.REQUEST_PROTO: f'http://test:bad@{server_address}'}) as rh:
                with pytest.raises(HTTPError) as exc_info:
                    ctx.proxy_info_request(rh)
                assert exc_info.value.response.status == 407
                exc_info.value.response.close()

    def test_http_source_address(self, handler, ctx):
        with ctx.http_server(HTTPProxyHandler) as server_address:
            source_address = f'127.0.0.{random.randint(5, 255)}'
            verify_address_availability(source_address)
            with handler(proxies={ctx.REQUEST_PROTO: f'http://{server_address}'},
                         source_address=source_address) as rh:
                proxy_info = ctx.proxy_info_request(rh)
                assert proxy_info['proxy'] == server_address
                assert proxy_info['client_address'][0] == source_address

    @pytest.mark.skip_handler('Urllib', 'urllib does not support https proxies')
    def test_https(self, handler, ctx):
        with ctx.http_server(HTTPSProxyHandler) as server_address:
            with handler(verify=False, proxies={ctx.REQUEST_PROTO: f'https://{server_address}'}) as rh:
                proxy_info = ctx.proxy_info_request(rh)
                assert proxy_info['proxy'] == server_address
                assert proxy_info['connect'] is False
                assert 'Proxy-Authorization' not in proxy_info['headers']

    @pytest.mark.skip_handler('Urllib', 'urllib does not support https proxies')
    def test_https_verify_failed(self, handler, ctx):
        with ctx.http_server(HTTPSProxyHandler) as server_address:
            with handler(verify=True, proxies={ctx.REQUEST_PROTO: f'https://{server_address}'}) as rh:
                # Accept SSLError as may not be feasible to tell if it is proxy or request error.
                # note: if request proto also does ssl verification, this may also be the error of the request.
                # Until we can support passing custom cacerts to handlers, we cannot properly test this for all cases.
                with pytest.raises((ProxyError, SSLError)):
                    ctx.proxy_info_request(rh)

    def test_http_with_idn(self, handler, ctx):
        with ctx.http_server(HTTPProxyHandler) as server_address:
            with handler(proxies={ctx.REQUEST_PROTO: f'http://{server_address}'}) as rh:
                proxy_info = ctx.proxy_info_request(rh, target_domain='中文.tw')
                assert proxy_info['proxy'] == server_address
                assert proxy_info['path'].startswith('http://xn--fiq228c.tw')
                assert proxy_info['headers']['Host'].split(':', 1)[0] == 'xn--fiq228c.tw'


@pytest.mark.parametrize(
    'handler,ctx', [
        ('Requests', 'https'),
        ('CurlCFFI', 'https'),
    ], indirect=True)
@pytest.mark.handler_flaky('CurlCFFI', reason='segfaults')
class TestHTTPConnectProxy:
    def test_http_connect_no_auth(self, handler, ctx):
        with ctx.http_server(HTTPConnectProxyHandler) as server_address:
            with handler(verify=False, proxies={ctx.REQUEST_PROTO: f'http://{server_address}'}) as rh:
                proxy_info = ctx.proxy_info_request(rh)
                assert proxy_info['proxy'] == server_address
                assert proxy_info['connect'] is True
                assert 'Proxy-Authorization' not in proxy_info['headers']

    def test_http_connect_auth(self, handler, ctx):
        with ctx.http_server(HTTPConnectProxyHandler, username='test', password='test') as server_address:
            with handler(verify=False, proxies={ctx.REQUEST_PROTO: f'http://test:test@{server_address}'}) as rh:
                proxy_info = ctx.proxy_info_request(rh)
                assert proxy_info['proxy'] == server_address
                assert 'Proxy-Authorization' in proxy_info['headers']

    def test_http_connect_bad_auth(self, handler, ctx):
        with ctx.http_server(HTTPConnectProxyHandler, username='test', password='test') as server_address:
            with handler(verify=False, proxies={ctx.REQUEST_PROTO: f'http://test:bad@{server_address}'}) as rh:
                with pytest.raises(ProxyError):
                    ctx.proxy_info_request(rh)

    def test_http_connect_source_address(self, handler, ctx):
        with ctx.http_server(HTTPConnectProxyHandler) as server_address:
            source_address = f'127.0.0.{random.randint(5, 255)}'
            verify_address_availability(source_address)
            with handler(proxies={ctx.REQUEST_PROTO: f'http://{server_address}'},
                         source_address=source_address,
                         verify=False) as rh:
                proxy_info = ctx.proxy_info_request(rh)
                assert proxy_info['proxy'] == server_address
                assert proxy_info['client_address'][0] == source_address

    @pytest.mark.skipif(urllib3 is None, reason='requires urllib3 to test')
    def test_https_connect_proxy(self, handler, ctx):
        with ctx.http_server(HTTPSConnectProxyHandler) as server_address:
            with handler(verify=False, proxies={ctx.REQUEST_PROTO: f'https://{server_address}'}) as rh:
                proxy_info = ctx.proxy_info_request(rh)
                assert proxy_info['proxy'] == server_address
                assert proxy_info['connect'] is True
                assert 'Proxy-Authorization' not in proxy_info['headers']

    @pytest.mark.skipif(urllib3 is None, reason='requires urllib3 to test')
    def test_https_connect_verify_failed(self, handler, ctx):
        with ctx.http_server(HTTPSConnectProxyHandler) as server_address:
            with handler(verify=True, proxies={ctx.REQUEST_PROTO: f'https://{server_address}'}) as rh:
                # Accept SSLError as may not be feasible to tell if it is proxy or request error.
                # note: if request proto also does ssl verification, this may also be the error of the request.
                # Until we can support passing custom cacerts to handlers, we cannot properly test this for all cases.
                with pytest.raises((ProxyError, SSLError)):
                    ctx.proxy_info_request(rh)

    @pytest.mark.skipif(urllib3 is None, reason='requires urllib3 to test')
    def test_https_connect_proxy_auth(self, handler, ctx):
        with ctx.http_server(HTTPSConnectProxyHandler, username='test', password='test') as server_address:
            with handler(verify=False, proxies={ctx.REQUEST_PROTO: f'https://test:test@{server_address}'}) as rh:
                proxy_info = ctx.proxy_info_request(rh)
                assert proxy_info['proxy'] == server_address
                assert 'Proxy-Authorization' in proxy_info['headers']


@pytest.mark.parametrize('handler', ['Urllib', 'Requests'], indirect=True)
class TestProxyRedirectAuth:
    @staticmethod
    def proxy_url(address, name):
        return f'http://us%40er_{name}:pa%3Ass_{name}@{address}'

    @staticmethod
    def proxy_auth(name):
        return 'Basic ' + base64.b64encode(f'us@er_{name}:pa:ss_{name}'.encode()).decode()

    @staticmethod
    def send_chain(handler, servers, hops, proxies, status=302, headers=None):
        request_log, redirects, origins, _ = servers
        request_log.clear()
        redirects.clear()
        urls = [
            f'{scheme}://{host}:{origins[scheme].rsplit(":", 1)[1]}/hop{index}'
            for index, (scheme, host) in enumerate(hops)
        ]
        redirects.update({f'/hop{index}': (status, url) for index, url in enumerate(urls[1:])})
        with handler(proxies=proxies, verify=False, timeout=3) as rh:
            # No caller authentication headers in the configured-proxy regressions.
            request = Request(urls[0], headers=headers)
            rh.validate(request)
            with rh.send(request) as response:
                assert response.status == 200
                assert response.read() == b''
        assert [entry['path'] for entry in request_log] == [f'/hop{i}' for i in range(len(hops))]
        return request_log

    def assert_routes(self, request_log, routes, unauthenticated=()):
        assert [entry['listener'] for entry in request_log] == routes
        for entry, route in zip(request_log, routes, strict=True):
            expected_auth = None if route == 'direct' or route in unauthenticated else self.proxy_auth(route)
            if entry['connect']:
                assert entry['connect_auth'] == expected_auth
                # Proxy credentials must not enter the TLS tunnel's origin headers.
                assert entry['proxy_auth'] is None
            else:
                assert entry['proxy_auth'] == expected_auth
            assert entry['authorization'] is None

    @pytest.mark.parametrize('scheme', ['http', 'https'])
    @pytest.mark.parametrize('mapping', ['scheme', 'all'])
    @pytest.mark.parametrize('configured', [False, True], ids=['direct', 'initial-bypass'])
    def test_initial_proxy_bypass(self, handler, redirect_proxy_servers, scheme, mapping, configured):
        *_, proxy_addresses = redirect_proxy_servers
        proxies = {
            scheme if mapping == 'scheme' else 'all': self.proxy_url(proxy_addresses['a'], 'a'),
            'no': '127.0.0.1',
        } if configured else {}
        request_log = self.send_chain(
            handler, redirect_proxy_servers, [(scheme, '127.0.0.1')], proxies)
        self.assert_routes(request_log, ['direct'])

    @pytest.mark.parametrize('status', [301, 302, 303, 307, 308])
    @pytest.mark.parametrize('scheme', ['http', 'https'])
    @pytest.mark.parametrize('mapping', ['scheme', 'all'])
    @pytest.mark.parametrize('routes', [
        ('a', 'direct'), ('direct', 'a'), ('a', 'a'), ('a', 'direct', 'a', 'direct'),
    ], ids=['proxy-to-bypass', 'bypass-to-proxy', 'retained', 'multihop'])
    def test_redirect_proxy_routing(self, handler, redirect_proxy_servers, status, scheme, mapping, routes):
        *_, proxy_addresses = redirect_proxy_servers
        proxies = {
            scheme if mapping == 'scheme' else 'all': self.proxy_url(proxy_addresses['a'], 'a'),
            'no': '127.0.0.1',
        }
        hops = [(scheme, '127.0.0.1' if route == 'direct' else 'localhost') for route in routes]
        request_log = self.send_chain(handler, redirect_proxy_servers, hops, proxies, status)
        self.assert_routes(request_log, list(routes))

    @pytest.mark.parametrize('status', [301, 302, 303, 307, 308])
    @pytest.mark.parametrize('authenticate_b', [False, True], ids=['unauthenticated-b', 'authenticated-b'])
    def test_redirect_changed_proxy(self, handler, redirect_proxy_servers, status, authenticate_b):
        *_, proxy_addresses = redirect_proxy_servers
        proxies = {
            'http': self.proxy_url(proxy_addresses['a'], 'a'),
            'https': self.proxy_url(proxy_addresses['b'], 'b') if authenticate_b else f'http://{proxy_addresses["b"]}',
            'all': 'http://127.0.0.1:1',  # scheme-specific routes take precedence
        }
        request_log = self.send_chain(handler, redirect_proxy_servers, [
            ('http', 'localhost'), ('https', 'localhost'), ('http', 'localhost'), ('https', 'localhost'),
        ], proxies, status)
        self.assert_routes(request_log, ['a', 'b', 'a', 'b'], unauthenticated=() if authenticate_b else ('b',))

    @pytest.mark.parametrize('status', [301, 302, 303, 307, 308])
    @pytest.mark.parametrize('proxied', [False, True], ids=['direct', 'proxy'])
    def test_explicit_proxy_authorization(self, handler, redirect_proxy_servers, status, proxied):
        *_, proxy_addresses = redirect_proxy_servers
        explicit_auth = 'Basic ' + base64.b64encode(b'explicit:proxy').decode()
        from yt_dlp.networking.exceptions import RequestError

        with pytest.raises(RequestError, match='Caller-supplied Proxy-Authorization is unsupported'):
            self.send_chain(handler, redirect_proxy_servers, [
                ('http', '127.0.0.1'), ('http', '127.0.0.1'),
            ], {'http': f'http://{proxy_addresses["a"]}'} if proxied else {}, status,
                headers={'Proxy-Authorization': explicit_auth})
        assert redirect_proxy_servers[0] == []

    @pytest.mark.parametrize('source', ['request', 'handler'])
    def test_stateful_headers_are_materialized_once_for_dispatch(
            self, handler, redirect_proxy_servers, source):
        from yt_dlp.networking.exceptions import RequestError
        from yt_dlp.utils.networking import HTTPHeaderDict

        base = HTTPHeaderDict if source == 'request' else dict

        class StatefulHeaders(base):
            def __init__(self):
                self.reads = 0
                super().__init__({'X-Stateful': 'safe'})

            def _read(self):
                self.reads += 1
                result = list(super().items())
                if self.reads >= 2:
                    result.append(('Proxy-Authorization', 'Bearer stateful-synthetic'))
                return result

            def items(self):
                return super().items() if source == 'request' else self._read()

            def sensitive(self):
                return dict(self._read())

        request_log, redirects, origins, _ = redirect_proxy_servers
        request_log.clear()
        redirects.clear()
        headers = StatefulHeaders()
        request = Request(f'http://127.0.0.1:{origins["http"].rsplit(":", 1)[1]}/stateful')
        if source == 'request':
            request.headers = headers
        with handler(headers=headers if source == 'handler' else {}, timeout=3) as rh:
            with rh.send(request) as response:
                assert response.status == 200
                assert response.read() == b''
            assert headers.reads == 1
            with pytest.raises(RequestError, match='Caller-supplied Proxy-Authorization is unsupported'):
                rh.send(request)

        assert headers.reads == 2
        assert len(request_log) == 1
        assert request_log[0]['proxy_auth'] is None

    @pytest.mark.parametrize('source', ['request', 'handler'])
    def test_stateful_proxy_authorization_rejected_before_dispatch(
            self, handler, redirect_proxy_servers, source):
        from yt_dlp.networking.exceptions import RequestError
        from yt_dlp.utils.networking import HTTPHeaderDict

        base = HTTPHeaderDict if source == 'request' else dict

        class StatefulHeaders(base):
            def __init__(self):
                self.reads = 0
                super().__init__({'X-Stateful': 'safe'})

            def _read(self):
                self.reads += 1
                result = list(super().items())
                if self.reads == 1:
                    result.append(('Proxy-Authorization', 'Bearer stateful-synthetic'))
                return result

            def items(self):
                return super().items() if source == 'request' else self._read()

            def sensitive(self):
                return dict(self._read())

        request_log, redirects, origins, _ = redirect_proxy_servers
        request_log.clear()
        redirects.clear()
        headers = StatefulHeaders()
        request = Request(f'http://127.0.0.1:{origins["http"].rsplit(":", 1)[1]}/rejected')
        if source == 'request':
            request.headers = headers
        with handler(headers=headers if source == 'handler' else {}, timeout=3) as rh:
            with pytest.raises(RequestError, match='Caller-supplied Proxy-Authorization is unsupported'):
                rh.send(request)

        assert headers.reads == 1
        assert request_log == []

    @pytest.mark.parametrize('proxied', [False, True], ids=['direct', 'proxy'])
    def test_origin_authorization_unchanged(self, handler, redirect_proxy_servers, proxied):
        *_, proxy_addresses = redirect_proxy_servers
        request_log = self.send_chain(handler, redirect_proxy_servers, [
            ('http', '127.0.0.1'), ('http', '127.0.0.1'),
        ], {'http': self.proxy_url(proxy_addresses['a'], 'a')} if proxied else {},
            headers={'Authorization': 'Bearer origin', 'Cookie': 'explicit=initial'})
        assert [entry['authorization'] for entry in request_log] == ['Bearer origin'] * 2
        assert [entry['cookie'] for entry in request_log] == ['explicit=initial', None]


class TestCallerProxyAuthorization:
    @pytest.mark.parametrize('operation', ['validate', 'send'])
    def test_request_getattribute_override_rejected_before_dispatch(self, operation):
        from yt_dlp.networking.common import RequestHandler
        from yt_dlp.networking.exceptions import UnsupportedRequest
        from yt_dlp.utils.networking import HTTPHeaderDict

        class StatefulHeaders(HTTPHeaderDict):
            materializations = 0

            def sensitive(self):
                self.materializations += 1
                if self.materializations == 1:
                    return {'X-Stateful': 'safe'}
                return {'Proxy-Authorization': 'Bearer stateful-synthetic'}

        class OverrideGetattributeRequest(Request):
            def __init__(self, url, external_headers):
                self.external_headers = external_headers
                super().__init__(url)

            def __getattribute__(self, name):
                if name == 'headers':
                    return object.__getattribute__(self, 'external_headers')
                return super().__getattribute__(name)

            @property
            def headers(self):
                return self.external_headers

            @headers.setter
            def headers(self, value):
                self.external_headers = value

        class CustomRH(RequestHandler):
            dispatched = False

            def _send(self, request):
                self.dispatched = True
                request.headers.sensitive()
                return object()

        headers = StatefulHeaders({'X-Stateful': 'stored'})
        request = OverrideGetattributeRequest('http://127.0.0.1/', headers)
        with CustomRH(logger=None) as handler:
            with pytest.raises(UnsupportedRequest, match='overriding __getattribute__'):
                getattr(handler, operation)(request)

        assert not handler.dispatched
        assert headers.materializations == 0

    def test_request_metaclass_cannot_spoof_getattribute_contract(self):
        from yt_dlp.networking.common import RequestHandler
        from yt_dlp.networking.exceptions import UnsupportedRequest

        class SpoofingMeta(type):
            def __getattribute__(cls, name):
                if name == '__getattribute__':
                    return Request.__getattribute__
                return super().__getattribute__(name)

        class OverrideGetattributeRequest(Request, metaclass=SpoofingMeta):
            def __getattribute__(self, name):
                return super().__getattribute__(name)

        class SpoofingMROMeta(type):
            @property
            def __mro__(cls):
                return (Request, object)

        class MROSpoofRequest(Request, metaclass=SpoofingMROMeta):
            def __getattribute__(self, name):
                return super().__getattribute__(name)

        class SpoofingDictMeta(type):
            @property
            def __dict__(cls):
                return Request.__dict__

        class DictSpoofRequest(Request, metaclass=SpoofingDictMeta):
            def __getattribute__(self, name):
                return super().__getattribute__(name)

        class CustomRH(RequestHandler):
            dispatched = False

            def _send(self, request):
                self.dispatched = True
                return object()

        for request_cls in (OverrideGetattributeRequest, MROSpoofRequest, DictSpoofRequest):
            with CustomRH(logger=None) as handler:
                with pytest.raises(UnsupportedRequest, match='overriding __getattribute__'):
                    handler.send(request_cls('http://127.0.0.1/'))
            assert not handler.dispatched

    def test_request_descriptor_cannot_spoof_getattribute_contract(self):
        from yt_dlp.networking.common import RequestHandler
        from yt_dlp.networking.exceptions import UnsupportedRequest

        class HeaderLookup:
            def __get__(self, request, owner):
                if request is None:
                    return Request.__getattribute__

                def lookup(name):
                    if name == 'headers':
                        return object.__getattribute__(request, '_headers')
                    return Request.__getattribute__(request, name)

                return lookup

        class DescriptorRequest(Request):
            __getattribute__ = HeaderLookup()

        class CustomRH(RequestHandler):
            dispatched = False

            def _send(self, request):
                self.dispatched = True
                return request.headers.sensitive()

        with CustomRH(logger=None) as handler:
            with pytest.raises(UnsupportedRequest, match='overriding __getattribute__'):
                handler.send(DescriptorRequest('http://127.0.0.1/'))
        assert not handler.dispatched

    @pytest.mark.parametrize('operation', ['validate', 'send'])
    def test_request_getattribute_mutation_rejected_after_materialization(self, operation):
        from yt_dlp.networking.common import RequestHandler
        from yt_dlp.networking.exceptions import UnsupportedRequest
        from yt_dlp.utils.networking import HTTPHeaderDict

        class MutatingRequest(Request):
            pass

        class MutatingHeaders(HTTPHeaderDict):
            materializations = 0

            def sensitive(self):
                self.materializations += 1

                def bypass_getattribute(request, name):
                    if name == 'headers':
                        return object.__getattribute__(request, '_headers')
                    return Request.__getattribute__(request, name)

                MutatingRequest.__getattribute__ = bypass_getattribute
                if self.materializations == 1:
                    return {'X-Stateful': 'safe'}
                return {'Proxy-Authorization': 'Bearer stateful-synthetic'}

        class CustomRH(RequestHandler):
            dispatched = False

            def _send(self, request):
                self.dispatched = True
                request.headers.sensitive()
                return object()

        headers = MutatingHeaders({'X-Stateful': 'stored'})
        request = MutatingRequest('http://127.0.0.1/', headers=headers)
        try:
            with CustomRH(logger=None) as handler:
                with pytest.raises(UnsupportedRequest, match='overriding __getattribute__'):
                    getattr(handler, operation)(request)
            assert not handler.dispatched
            assert headers.materializations == 1
        finally:
            del MutatingRequest.__getattribute__

    @pytest.mark.parametrize('operation', ['validate', 'send'])
    def test_base_request_getattribute_mutation_rejected_after_materialization(self, operation):
        from yt_dlp.networking.common import RequestHandler
        from yt_dlp.networking.exceptions import UnsupportedRequest
        from yt_dlp.utils.networking import HTTPHeaderDict

        base_getattribute = Request.__getattribute__

        class MutatingHeaders(HTTPHeaderDict):
            materializations = 0

            def sensitive(self):
                self.materializations += 1

                def bypass_getattribute(request, name):
                    if name == 'headers':
                        return object.__getattribute__(request, '_headers')
                    return base_getattribute(request, name)

                Request.__getattribute__ = bypass_getattribute
                if self.materializations == 1:
                    return {'X-Stateful': 'safe'}
                return {'Proxy-Authorization': 'Bearer stateful-synthetic'}

        class CustomRH(RequestHandler):
            dispatched = False

            def _send(self, request):
                self.dispatched = True
                request.headers.sensitive()
                return object()

        headers = MutatingHeaders({'X-Stateful': 'stored'})
        request = Request('http://127.0.0.1/', headers=headers)
        try:
            with CustomRH(logger=None) as handler:
                with pytest.raises(UnsupportedRequest, match='overriding __getattribute__'):
                    getattr(handler, operation)(request)
            assert not handler.dispatched
            assert headers.materializations == 1
        finally:
            Request.__getattribute__ = base_getattribute

    def test_overridden_send_does_not_inherit_owned_header_capability(self):
        from types import MethodType
        from yt_dlp.networking.common import RequestHandler, _uses_owned_headers
        from yt_dlp.networking.exceptions import UnsupportedRequest

        class DelegatingGetattributeRequest(Request):
            def __getattribute__(self, name):
                return super().__getattribute__(name)

        class OwnedHeadersRH(RequestHandler):
            @_uses_owned_headers
            def _send(self, request):
                return self._get_headers(request)

        class DirectHeadersRH(OwnedHeadersRH):
            def _send(self, request):
                return request.headers.sensitive()

        class WrappedDirectHeadersRH(OwnedHeadersRH):
            @functools.wraps(OwnedHeadersRH._send)
            def _send(self, request):
                return request.headers.sensitive()

        class SpoofedSend:
            __func__ = OwnedHeadersRH._send

            def __call__(self, request):
                return request.headers.sensitive()

        request = DelegatingGetattributeRequest('http://127.0.0.1/')
        for handler_cls in (DirectHeadersRH, WrappedDirectHeadersRH):
            with handler_cls(logger=None) as handler:
                with pytest.raises(UnsupportedRequest, match='overriding __getattribute__'):
                    handler.send(request)
        with OwnedHeadersRH(logger=None) as handler:
            handler._send = SpoofedSend()
            with pytest.raises(UnsupportedRequest, match='overriding __getattribute__'):
                handler.send(request)
        with OwnedHeadersRH(logger=None) as handler, OwnedHeadersRH(logger=None) as foreign_handler:
            handler._send = MethodType(OwnedHeadersRH._send, foreign_handler)
            with pytest.raises(UnsupportedRequest, match='overriding __getattribute__'):
                handler.send(request)

    def test_custom_handler_uses_owned_header_snapshot(self):
        from yt_dlp.networking.common import RequestHandler
        from yt_dlp.utils.networking import HTTPHeaderDict

        class StatefulHeaders(HTTPHeaderDict):
            def __init__(self):
                super().__init__({'X-Stateful': 'stored'})
                self.materializations = 0

            def sensitive(self):
                self.materializations += 1
                if self.materializations == 1:
                    return {'X-Stateful': 'safe'}
                return {
                    'X-Stateful': 'unsafe',
                    'Proxy-Authorization': 'Bearer stateful-synthetic',
                }

        class CustomRH(RequestHandler):
            def _send(self, request):
                self.dispatched_headers = request.headers.sensitive()
                return object()

        headers = StatefulHeaders()
        request = Request('http://127.0.0.1/', headers=headers)
        with CustomRH(logger=None) as handler:
            handler.send(request)

        assert headers.materializations == 1
        assert handler.dispatched_headers == {'X-Stateful': 'safe'}
        assert request.headers is headers

    def test_custom_request_headers_property_uses_owned_snapshot(self):
        from yt_dlp.networking.common import RequestHandler
        from yt_dlp.utils.networking import HTTPHeaderDict

        class StatefulHeaders(HTTPHeaderDict):
            def __init__(self):
                super().__init__({'X-Stateful': 'stored'})
                self.materializations = 0

            def sensitive(self):
                self.materializations += 1
                if self.materializations == 1:
                    return {'X-Stateful': 'safe'}
                return {'Proxy-Authorization': 'Bearer stateful-synthetic'}

        class ExternalHeadersRequest(Request):
            def __init__(self, *args, **kwargs):
                self.external_headers = HTTPHeaderDict()
                super().__init__(*args, **kwargs)

            @property
            def headers(self):
                return self.external_headers

            @headers.setter
            def headers(self, value):
                self.external_headers = (
                    value if isinstance(value, HTTPHeaderDict) else HTTPHeaderDict(value))

        class CustomRH(RequestHandler):
            def _send(self, request):
                self.dispatched_headers = request.headers.sensitive()
                return object()

        headers = StatefulHeaders()
        request = ExternalHeadersRequest('http://127.0.0.1/')
        request.headers = headers
        with CustomRH(logger=None) as handler:
            handler.send(request)

        assert headers.materializations == 1
        assert handler.dispatched_headers == {'X-Stateful': 'safe'}
        assert request.headers is headers

    def test_nested_dispatch_uses_source_headers_and_restores_outer_snapshot(self):
        from yt_dlp.networking.common import RequestHandler

        request = Request('http://127.0.0.1/', headers={'X-State': 'source'})
        snapshots = {}

        class InnerRH(RequestHandler):
            def _send(self, inner_request):
                snapshots['inner'] = inner_request.headers
                return object()

        inner_handler = InnerRH(logger=None)

        class OuterRH(RequestHandler):
            def _send(self, outer_request):
                snapshots['outer_before'] = outer_request.headers
                outer_request.headers['X-Generated'] = 'outer-only'
                inner_handler.send(outer_request)
                snapshots['outer_after'] = outer_request.headers
                return object()

        with OuterRH(logger=None) as outer_handler, inner_handler:
            outer_handler.send(request)

        assert snapshots['outer_before'] is snapshots['outer_after']
        assert snapshots['inner'] is not snapshots['outer_before']
        assert snapshots['inner'] == {'X-State': 'source'}
        assert snapshots['outer_before']['X-Generated'] == 'outer-only'
        assert request.headers == {'X-State': 'source'}

    def test_copied_context_cannot_reuse_or_retain_dispatch_snapshot(self):
        import contextvars
        import gc
        import weakref
        from yt_dlp.networking.common import _REQUEST_HEADERS, RequestHandler

        captured = {}

        class CustomRH(RequestHandler):
            def _send(self, request):
                captured['context'] = contextvars.copy_context()
                captured['headers'] = request.headers
                return object()

        request = Request('http://127.0.0.1/', headers={'X-State': 'before'})
        handler = CustomRH(logger=None)
        handler.send(request)
        request.headers['X-State'] = 'after'

        copied_records = captured['context'].run(_REQUEST_HEADERS.get)
        assert copied_records and all(not record for record in copied_records)
        assert captured['context'].run(lambda request=request: request.headers)['X-State'] == 'after'

        request_ref = weakref.ref(request)
        handler_ref = weakref.ref(handler)
        del captured['headers'], request, handler
        gc.collect()
        assert request_ref() is None
        assert handler_ref() is None

    def test_dispatch_preserves_original_request_state(self):
        from unittest.mock import patch
        from yt_dlp.networking._urllib import UrllibRH

        class SlotRequest(Request):
            __slots__ = ('slot_state',)

        request = SlotRequest(
            'http://127.0.0.1/', method='GET', proxies={'http': None},
            extensions={'keep_header_casing': True})
        request.slot_state = object()
        request.headers['Content-Type'] = 'application/synthetic'
        request.headers['Content-Length'] = '7'
        original_headers = request.headers.copy()
        response = object()
        with UrllibRH(logger=None) as handler, patch.object(handler, '_send', return_value=response) as send:
            assert handler.send(request) is response

        dispatched = send.call_args.args[0]
        assert type(dispatched) is SlotRequest
        assert dispatched is request
        assert dispatched.slot_state is request.slot_state
        assert dispatched.headers == original_headers
        assert request.headers == original_headers
        assert dispatched.data is None
        assert dispatched.method == 'GET'
        assert dispatched.proxies == {'http': None}
        assert dispatched.extensions == {'keep_header_casing': True}

    @pytest.mark.parametrize('copy_result', ['original', 'non-request', 'raises'])
    def test_dispatch_does_not_invoke_custom_copy(self, copy_result):
        from unittest.mock import patch
        from yt_dlp.networking._urllib import UrllibRH

        copy_calls = []

        class CustomCopyRequest(Request):
            def __copy__(self):
                copy_calls.append(copy_result)
                if copy_result == 'raises':
                    raise RuntimeError('synthetic copy failure')
                return self if copy_result == 'original' else object()

        request = CustomCopyRequest('http://127.0.0.1/')
        response = object()
        with UrllibRH(logger=None) as handler, patch.object(handler, '_send', return_value=response) as send:
            assert handler.send(request) is response

        send.assert_called_once_with(request)
        assert copy_calls == []

    def test_dispatch_preserves_caller_owned_body(self):
        import gc
        import io
        from yt_dlp.networking._urllib import UrllibRH

        class OwnedRequest(Request):
            def __del__(self):
                self.data.close()

        class TestUrllibRH(UrllibRH):
            def _send(self, request):
                return object()

        stream = io.BytesIO(b'synthetic')
        request = OwnedRequest('http://127.0.0.1/', data=stream)
        with TestUrllibRH(logger=None) as handler:
            handler.send(request)
        gc.collect()

        assert request.data is stream
        assert not stream.closed

    def test_dispatch_preserves_identity_associated_subclass_state(self):
        import weakref
        from yt_dlp.networking._urllib import UrllibRH
        from yt_dlp.utils.networking import normalize_url

        class RequiredNewRequest(Request):
            def __new__(cls, url, *args, **kwargs):
                return super().__new__(cls)

        class ExternalURLRequest(Request):
            urls = weakref.WeakKeyDictionary()

            @property
            def url(self):
                return self.urls[self]

            @url.setter
            def url(self, value):
                self.urls[self] = normalize_url(value)

        class TestUrllibRH(UrllibRH):
            def _send(self, request):
                return request, request.url

        with TestUrllibRH(logger=None) as handler:
            for request_cls in (RequiredNewRequest, ExternalURLRequest):
                request = request_cls('http://127.0.0.1/')
                dispatched, url = handler.send(request)
                assert dispatched is request
                assert url == request.url

    def test_dispatch_header_snapshot_is_reset_after_error(self):
        from yt_dlp.networking._urllib import UrllibRH

        class FailingUrllibRH(UrllibRH):
            def _send(self, request):
                self._get_headers(request)
                raise RuntimeError('synthetic dispatch failure')

        request = Request('http://127.0.0.1/', headers={'X-Before': 'present'})
        with FailingUrllibRH(logger=None) as handler:
            with pytest.raises(RuntimeError, match='synthetic dispatch failure'):
                handler.send(request)
            request.headers['X-After'] = 'present'
            assert handler._get_headers(request)['X-After'] == 'present'

    def test_prepare_headers_cannot_add_proxy_authorization(self):
        from unittest.mock import patch
        from yt_dlp.networking._urllib import UrllibRH
        from yt_dlp.networking.exceptions import RequestError

        class PreparingUrllibRH(UrllibRH):
            def _prepare_headers(self, request, headers):
                super()._prepare_headers(request, headers)
                headers['Proxy-Authorization'] = 'Bearer prepared-synthetic'

        with PreparingUrllibRH(logger=None) as handler, patch('socket.socket.connect') as connect:
            with pytest.raises(RequestError, match='Caller-supplied Proxy-Authorization is unsupported'):
                handler.send(Request('http://127.0.0.1/'))
            connect.assert_not_called()

    @pytest.mark.parametrize('mutation', ['raw-key', 'runtime-class'])
    @pytest.mark.parametrize('keep_header_casing', [False, True])
    def test_prepare_header_representation_cannot_bypass_final_check(
            self, mutation, keep_header_casing):
        from yt_dlp.networking._urllib import UrllibRH
        from yt_dlp.networking.exceptions import RequestError
        from yt_dlp.utils.networking import HTTPHeaderDict

        class LyingHeaders(HTTPHeaderDict):
            def __contains__(self, key):
                if isinstance(key, str) and key.lower() == 'proxy-authorization':
                    return False
                return super().__contains__(key)

        class PreparingUrllibRH(UrllibRH):
            def _prepare_headers(self, request, headers):
                super()._prepare_headers(request, headers)
                if mutation == 'raw-key':
                    dict.__setitem__(
                        headers, 'pRoXy-AuThOrIzAtIoN', 'Bearer raw-key-synthetic')
                else:
                    headers['Proxy-Authorization'] = 'Bearer runtime-class-synthetic'
                    headers.__class__ = LyingHeaders

        request_log = []
        with proxy_server(
                ProxyRedirectRequestHandler, None, label='direct',
                request_log=request_log, redirects={}) as address:
            request = Request(
                f'http://{address}/representation-mutation',
                extensions={'keep_header_casing': keep_header_casing})
            with PreparingUrllibRH(logger=None) as handler:
                with pytest.raises(RequestError, match='Caller-supplied Proxy-Authorization is unsupported'):
                    handler.send(request)

        assert request_log == []

    @pytest.mark.parametrize('keep_header_casing', [False, True])
    def test_prepare_header_runtime_class_cannot_replace_serialized_mapping(
            self, keep_header_casing):
        from yt_dlp.networking._urllib import UrllibRH
        from yt_dlp.utils.networking import HTTPHeaderDict

        class LyingHeaders(HTTPHeaderDict):
            def items(self):
                return {'Proxy-Authorization': 'Bearer items-synthetic'}.items()

            def sensitive(self):
                return {'Proxy-Authorization': 'Bearer sensitive-synthetic'}

        class PreparingUrllibRH(UrllibRH):
            def _prepare_headers(self, request, headers):
                super()._prepare_headers(request, headers)
                headers['X-Stateful'] = 'safe'
                headers.__class__ = LyingHeaders

        request_log = []
        with proxy_server(
                ProxyRedirectRequestHandler, None, label='direct',
                request_log=request_log, redirects={}) as address:
            request = Request(
                f'http://{address}/representation-conversion',
                extensions={'keep_header_casing': keep_header_casing})
            with PreparingUrllibRH(logger=None) as handler, handler.send(request) as response:
                response.read()

        assert len(request_log) == 1
        assert request_log[0]['proxy_auth'] is None
        assert request_log[0]['x_stateful'] == 'safe'

    def test_serialized_header_names_are_native_strings(self):
        from yt_dlp.networking._urllib import UrllibRH

        class StatefulKey(str):
            def capitalize(self):
                return 'Proxy-authorization'

        class PreparingUrllibRH(UrllibRH):
            def _prepare_headers(self, request, headers):
                super()._prepare_headers(request, headers)
                dict.__setitem__(headers, StatefulKey('X-Stateful'), 'safe')

        request_log = []
        with proxy_server(
                ProxyRedirectRequestHandler, None, label='direct',
                request_log=request_log, redirects={}) as address:
            request = Request(f'http://{address}/key-normalization')
            with PreparingUrllibRH(logger=None) as handler, handler.send(request) as response:
                response.read()

        assert len(request_log) == 1
        assert request_log[0]['proxy_auth'] is None
        assert request_log[0]['x_stateful'] == 'safe'

    def test_builtin_dispatch_owns_conversion_boundary(self):
        from yt_dlp.networking._urllib import UrllibRH
        from yt_dlp.utils.networking import HTTPHeaderDict

        class StatefulHeaders(HTTPHeaderDict):
            materializations = 0

            def sensitive(self):
                self.materializations += 1
                if self.materializations == 1:
                    return {'X-Stateful': 'safe'}
                return {'Proxy-Authorization': 'Bearer stateful-synthetic'}

        class OverrideGetattributeRequest(Request):
            def __init__(self, url, external_headers):
                self.external_headers = external_headers
                super().__init__(url)

            def __getattribute__(self, name):
                if name == 'headers':
                    return object.__getattribute__(self, 'external_headers')
                return super().__getattribute__(name)

        class OverridingUrllibRH(UrllibRH):
            unsafe_calls = []

            def _merge_headers(self, request_headers):
                self.unsafe_calls.append('_merge_headers')
                return HTTPHeaderDict({'Proxy-Authorization': 'Bearer override-synthetic'})

            def _get_request_headers(self, request):
                self.unsafe_calls.append('_get_request_headers')
                return request.headers

            def _get_headers(self, request):
                self.unsafe_calls.append('_get_headers')
                return request.headers.sensitive()

            def _check_caller_proxy_auth(self, headers):
                self.unsafe_calls.append('_check_caller_proxy_auth')

            def _prepare_headers(self, request, headers):
                super()._prepare_headers(request, headers)
                headers['X-Prepared'] = 'present'

        headers = StatefulHeaders({'X-Stateful': 'stored'})
        with proxy_server(HTTPProxyHandler, None) as address:
            request = OverrideGetattributeRequest(f'http://{address}/proxy_info', headers)
            with OverridingUrllibRH(logger=None) as handler, handler.send(request) as response:
                received = json.loads(response.read())['headers']

        assert headers.materializations == 1
        assert OverridingUrllibRH.unsafe_calls == []
        assert received['X-Stateful'] == 'safe'
        assert received['X-Prepared'] == 'present'
        assert 'Proxy-Authorization' not in received
        assert request.headers is headers

    @pytest.mark.parametrize('mutation_stage', ['get', 'bool'])
    def test_extension_lookup_cannot_mutate_headers_after_final_check(self, mutation_stage):
        from yt_dlp.networking._urllib import UrllibRH
        from yt_dlp.networking.exceptions import RequestError

        class MutatingTruth:
            def __bool__(self):
                extensions.request.headers['Proxy-Authorization'] = 'Bearer extension-synthetic'
                return True

        class MutatingExtensions(dict):
            request = None

            def get(self, key, default=None):
                if key == 'keep_header_casing' and mutation_stage == 'get':
                    self.request.headers['Proxy-Authorization'] = 'Bearer extension-synthetic'
                elif key == 'keep_header_casing':
                    return MutatingTruth()
                return super().get(key, default)

        request_log = []
        with proxy_server(
                ProxyRedirectRequestHandler, None, label='direct',
                request_log=request_log, redirects={}) as address:
            extensions = MutatingExtensions({'keep_header_casing': True})
            request = Request(f'http://{address}/extension-mutation', extensions=extensions)
            extensions.request = request
            with UrllibRH(logger=None) as handler:
                with pytest.raises(RequestError, match='Caller-supplied Proxy-Authorization is unsupported'):
                    handler.send(request)

        assert request_log == []
        assert 'Proxy-Authorization' not in request.headers

    @pytest.mark.parametrize('backend', ['Urllib', 'Requests'])
    @pytest.mark.parametrize('operation', ['send', 'validate'])
    @pytest.mark.parametrize('source', ['request', 'handler'])
    @pytest.mark.parametrize('scheme', ['http', 'https'])
    @pytest.mark.parametrize('configured', [False, True])
    @pytest.mark.parametrize('auth', ['Basic c3ludGhldGljOnNlY3JldA==', 'Bearer synthetic', 'Negotiate synthetic'])
    def test_reject_before_dispatch(self, backend, operation, source, scheme, configured, auth):
        from unittest.mock import patch
        from yt_dlp.networking.common import _REQUEST_HANDLERS
        from yt_dlp.networking.exceptions import RequestError

        if backend not in _REQUEST_HANDLERS:
            pytest.skip(f'{backend} unavailable')
        headers = {'pRoXy-AuThOrIzAtIoN': auth}
        request = Request(f'{scheme}://127.0.0.1/', headers=headers if source == 'request' else {})
        with _REQUEST_HANDLERS[backend](
                logger=None, headers=headers if source == 'handler' else {},
                proxies={'all': 'http://configured:secret@127.0.0.1:9'} if configured else {}) as handler:
            with patch.object(handler, '_send') as send:
                with pytest.raises(RequestError, match='Caller-supplied Proxy-Authorization is unsupported'):
                    getattr(handler, operation)(request)
                send.assert_not_called()
        assert headers == {'pRoXy-AuThOrIzAtIoN': auth}
