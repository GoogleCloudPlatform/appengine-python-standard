#!/usr/bin/env python
#
# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
#
"""Loopback HTTP tests for default_api_stub using urllib3.PoolManager."""

from http import server as http_server
import os
import socket
import threading

from absl.testing import absltest
from google.appengine.ext.remote_api import remote_api_bytes_pb2 as remote_api_pb2
from google.appengine.runtime import apiproxy_errors
from google.appengine.runtime import default_api_stub
from google.appengine.runtime.context import ctx_test_util

_TEST_TICKET = 'test-ticket'
_REQUEST_PAYLOAD = b'request-payload'
_RESPONSE_PAYLOAD = b'response-payload'


class _FakeRequest:

  def __init__(self, payload=_REQUEST_PAYLOAD):
    self._payload = payload

  def SerializeToString(self):
    return self._payload


class _FakeResponse:

  def __init__(self):
    self.data = None

  def ParseFromString(self, data):
    self.data = data


class _LoopbackServer(http_server.ThreadingHTTPServer):
  allow_reuse_address = True
  daemon_threads = True


@ctx_test_util.isolated_context(backup_and_restore_os_environ=True)
class DefaultApiStubUrllib3Test(absltest.TestCase):
  """Exercises DefaultApiStub against a local HTTP server via urllib3."""

  def setUp(self):
    super().setUp()
    self.stub = default_api_stub.DefaultApiStub()
    self.addCleanup(self.stub.http.clear)
    self.addCleanup(self.stub.thread_pool.shutdown, wait=True)

    prev_use_ticket = (
        default_api_stub.DefaultApiStub.ShouldUseRequestSecurityTicketForThread()
    )
    default_api_stub.DefaultApiStub.SetUseRequestSecurityTicketForThread(True)
    self.addCleanup(
        default_api_stub.DefaultApiStub.SetUseRequestSecurityTicketForThread,
        prev_use_ticket,
    )
    ctx_test_util.set_both(default_api_stub.TICKET_HEADER, _TEST_TICKET)

  def _start_server(
      self,
      status=200,
      response_body=b'',
      request_received=None,
      release_response=None,
  ):
    recorded = []

    class _Handler(http_server.BaseHTTPRequestHandler):

      def do_POST(self):  # pylint: disable=invalid-name
        content_length = int(self.headers.get('Content-Length', 0))
        body = self.rfile.read(content_length)
        recorded.append({
            'path': self.path,
            'headers': {k.lower(): v for k, v in self.headers.items()},
            'body': body,
        })
        if request_received is not None:
          request_received.set()
        if release_response is not None:
          release_response.wait(timeout=5.0)
          return
        self.send_response(status)
        self.send_header('Content-Type', default_api_stub.RPC_CONTENT_TYPE)
        self.send_header('Content-Length', str(len(response_body)))
        self.end_headers()
        self.wfile.write(response_body)

      def log_message(self, format, *args):  # pylint: disable=redefined-builtin
        pass

    server = _LoopbackServer(('127.0.0.1', 0), _Handler)
    thread = threading.Thread(
        target=server.serve_forever,
        kwargs={'poll_interval': 0.05},
        daemon=True,
    )
    thread.start()

    def _stop():
      if release_response is not None:
        release_response.set()
      server.shutdown()
      server.server_close()
      thread.join(timeout=5.0)

    self.addCleanup(_stop)
    os.environ['API_HOST'] = '127.0.0.1'
    os.environ['API_PORT'] = str(server.server_port)
    return recorded

  def test_success(self):
    wire_response = remote_api_pb2.Response(
        response=_RESPONSE_PAYLOAD
    ).SerializeToString()
    recorded = self._start_server(status=200, response_body=wire_response)

    response = _FakeResponse()
    self.stub.MakeSyncCall(
        'memcache', 'Get', _FakeRequest(_REQUEST_PAYLOAD), response
    )

    self.assertEqual(response.data, _RESPONSE_PAYLOAD)
    self.assertLen(recorded, 1)
    req = recorded[0]
    self.assertEqual(req['path'], default_api_stub.PROXY_PATH)
    self.assertEqual(
        req['headers']['content-type'], default_api_stub.RPC_CONTENT_TYPE
    )
    self.assertEqual(
        req['headers'][default_api_stub.SERVICE_ENDPOINT_HEADER.lower()],
        default_api_stub.SERVICE_ENDPOINT_NAME,
    )
    self.assertEqual(
        req['headers'][default_api_stub.SERVICE_METHOD_HEADER.lower()],
        default_api_stub.APIHOST_METHOD,
    )
    self.assertEqual(
        req['headers'][default_api_stub.SERVICE_DEADLINE_HEADER.lower()],
        str(default_api_stub.DEFAULT_TIMEOUT),
    )
    parsed_request = remote_api_pb2.Request.FromString(req['body'])
    self.assertEqual(parsed_request.service_name, 'memcache')
    self.assertEqual(parsed_request.method, 'Get')
    self.assertEqual(parsed_request.request_id, _TEST_TICKET)
    self.assertEqual(parsed_request.request, _REQUEST_PAYLOAD)

  def test_non_200_status(self):
    self._start_server(status=503, response_body=b'unavailable')

    with self.assertRaisesRegex(
        apiproxy_errors.RPCFailedError,
        r'Proxy returned HTTP status 503 Service Unavailable',
    ):
      self.stub.MakeSyncCall(
          'memcache', 'Get', _FakeRequest(), _FakeResponse()
      )

  def test_rpc_error(self):
    wire_response = remote_api_pb2.Response(
        rpc_error=remote_api_pb2.RpcError(
            code=remote_api_pb2.RpcError.OVER_QUOTA,
            detail='quota exhausted',
        )
    ).SerializeToString()
    self._start_server(status=200, response_body=wire_response)

    with self.assertRaisesRegex(
        apiproxy_errors.OverQuotaError,
        r'memcache\.Get\(\).*quota exhausted',
    ):
      self.stub.MakeSyncCall(
          'memcache', 'Get', _FakeRequest(), _FakeResponse()
      )

  def test_application_error(self):
    wire_response = remote_api_pb2.Response(
        application_error=remote_api_pb2.ApplicationError(
            code=42,
            detail='bad input',
        )
    ).SerializeToString()
    self._start_server(status=200, response_body=wire_response)

    with self.assertRaises(apiproxy_errors.ApplicationError) as cm:
      self.stub.MakeSyncCall(
          'memcache', 'Get', _FakeRequest(), _FakeResponse()
      )

    self.assertEqual(cm.exception.application_error, 42)
    self.assertEqual(cm.exception.error_detail, 'bad input')

  def test_read_timeout(self):
    request_received = threading.Event()
    release_response = threading.Event()
    recorded = self._start_server(
        request_received=request_received,
        release_response=release_response,
    )

    rpc = self.stub.CreateRPC()
    try:
      rpc.MakeCall(
          'memcache', 'Get', _FakeRequest(), _FakeResponse(), deadline=0.1
      )
      rpc.Wait()
      with self.assertRaises(apiproxy_errors.DeadlineExceededError):
        rpc.CheckSuccess()
    finally:
      release_response.set()

    self.assertTrue(request_received.is_set())
    self.assertEqual(
        recorded[0]['headers'][
            default_api_stub.SERVICE_DEADLINE_HEADER.lower()
        ],
        '0.1',
    )

  def test_connection_refused(self):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
      sock.bind(('127.0.0.1', 0))
      port = sock.getsockname()[1]
    os.environ['API_HOST'] = '127.0.0.1'
    os.environ['API_PORT'] = str(port)

    with self.assertRaisesRegex(
        apiproxy_errors.RPCFailedError,
        r'The remote RPC to the application server failed for call'
        r' memcache\.Get\(\)\.',
    ):
      self.stub.MakeSyncCall(
          'memcache', 'Get', _FakeRequest(), _FakeResponse()
      )


if __name__ == '__main__':
  absltest.main()
