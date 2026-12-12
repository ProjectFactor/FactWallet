import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from aiohttp import web
from aiohttp.web_urldispatcher import StaticResource

from electrum.plugins.payserver.payserver import PayServer


class TestPayserverStaticRoot(unittest.TestCase):
    def test_vendor_route_rejects_parent_file(self):
        with tempfile.TemporaryDirectory() as directory:
            www = Path(directory) / 'www'
            vendor = www / 'vendor'
            vendor.mkdir(parents=True)
            (www / 'marker.txt').write_text('probe')

            server = PayServer.__new__(PayServer)
            server.WWW_DIR = str(www)
            server.config = SimpleNamespace(PAYSERVER_ROOT='/pay', PAYSERVER_ALLOW_CREATE_INVOICE=False)
            app = server.make_app()
            route = next(resource for resource in app.router.resources()
                         if isinstance(resource, StaticResource) and resource.get_info()['prefix'] == '/pay/vendor')

            with self.assertRaises(web.HTTPNotFound):
                route._resolve_path_to_response(vendor / '../marker.txt')
