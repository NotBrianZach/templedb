import unittest
from unittest.mock import patch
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
