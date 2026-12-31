import unittest
from unittest.mock import patch
import pytest

# The bare pytest shell has no fastapi, and an ImportError here aborts the
# whole run at collection. The flake devShell and CI both have it.
pytest.importorskip("fastapi")

from fastapi import HTTPException
from starlette.requests import Request
from gui_pages import transfer_lab as lab


def request(origin='http://localhost:8080'):
    return Request(dict(type='http',method='POST',scheme='http',path='/transfer-lab/preview/launch',
                        query_string=b'',client=('127.0.0.1',123),
                        headers=[(b'host',b'localhost:8080'),(b'origin',origin.encode()),
                                 (b'x-bza-launch',b'paired')]))


class TransferLabTests(unittest.TestCase):
    def test_reject_untrusted(self):
        with self.assertRaises(HTTPException):
            lab.local(request('https://example.org'))
        with self.assertRaises(HTTPException):
            lab.call('outside')
        with self.assertRaises(HTTPException):
            lab.launch(request(),'preview',dict(source='a'*32,profile='other'))

    @patch.object(lab,'call')
    def test_forward_only_selected_profile(self,call):
        lab.launch(request(),'stable',dict(source='a'*32,profile='dual-gpu',extra='ignored'))
        call.assert_called_once_with('stable',dict(source='a'*32,profile='dual-gpu'))

    def test_another_program_on_the_port_is_named(self):
        """Another service's page is not JSON, and its 404 is not an old version of the lab."""
        import http.server, threading
        class Other(http.server.BaseHTTPRequestHandler):
            code = 200
            def do_GET(self):
                self.send_response(self.code)
                self.end_headers()
                self.wfile.write(b'<html>')
            def log_message(self,*_): pass
        with http.server.HTTPServer(('127.0.0.1',0),Other) as server:
            threading.Thread(target=server.serve_forever,daemon=True).start()
            with patch.dict(lab.DEPLOYMENTS,stable=server.server_port):
                for Other.code in (200,404,401):
                    with self.assertRaises(HTTPException) as caught:
                        lab.call('stable')
                    self.assertEqual(caught.exception.status_code,502)
                    self.assertIn(str(server.server_port),caught.exception.detail)
            server.shutdown()

    def test_page_shows_uncertainty_and_controls(self):
        for part in ('ci95','res.checks','Did not pass','without controls or uncertainty',"'starting','running'"):
            self.assertIn(part,lab.PAGE)
