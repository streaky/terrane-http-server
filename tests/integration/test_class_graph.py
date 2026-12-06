"""Compare the experimental graph export with exact selection through the live API."""
import http.client
import json
import os
from pathlib import Path
import select
import subprocess
import tempfile
import unittest

PACKAGE = Path(__file__).resolve().parents[2]
SOURCE = '''namespace graph-test
from /core/collections import list
from /core/errors import throwable
from /core/networking import listen-tcp
from /streaky/http-server import api, create-application
from /streaky/http-server/annotations import route-group, endpoint, body
from /generated/http-server import mount-annotated
from /archive import item as archived-item

public class item
    @[doc; Display name from the catalog.]
    name string = 'one'

public class page
    items list of item = list;
    archived list of archived-item = list;

@[route-group; prefix = '/api']
class catalog uses api
{handler}

async function main throws throwable;
    app = mount-annotated; (create-application;)
    listener = await listen-tcp; '127.0.0.1:0'
    print; listener.local-address
    await app.serve-listener; move listener

main
'''
GET = """    @[endpoint; path = '/items']
    async function items page;
        result = instance page;
        result.items.append; (instance item;)
        result.archived.append; (instance archived-item;)
        return result"""
POST = """    @[endpoint; method = 'POST', path = '/items']
    async function items page; @[body;] incoming page
        return incoming"""
ROOTS = ['catalog', 'page']
EXACT = ROOTS + ['catalog::items', 'page::items', 'item', 'item::name']
EXACT += ['page::archived', '/archive::item', '/archive::item::year']


class GraphSelection(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        workspace = tempfile.TemporaryDirectory()
        cls.addClassCleanup(workspace.cleanup)
        cls.root = Path(workspace.name)
        (cls.root / 'src').mkdir()
        cls.source = cls.root / 'src/main.trn'
        (cls.root / 'archive').mkdir()
        (cls.root / 'archive/model.trn').write_text("namespace archive\npublic class item\n    year int = 2020\n")

    def build(self, tool, names):
        (self.root / 'package.toml').write_text(f'''package = "graph-test"
artifact = "executable"
[namespaces]
graph-test = "src"
archive = "archive"
[terrane-dependencies.streaky.http-server]
path = {json.dumps(os.path.relpath(PACKAGE, self.root))}
[consumers.http]
tool = "streaky/http-server::{tool}"
declarations = {json.dumps([name if name.startswith('/') else '/graph-test::' + name for name in names])}
''')
        return subprocess.run([os.getenv('TERRANE', 'terrane'), 'build', '.'], cwd=self.root,
                              capture_output=True, text=True, timeout=1200)

    def responses(self, built, method='GET', payload=None):
        self.assertEqual(built.returncode, 0, built.stderr[-4000:])
        server = subprocess.Popen([built.stdout.strip().splitlines()[-1]], stdout=subprocess.PIPE, text=True)
        try:
            self.assertTrue(select.select([server.stdout], [], [], 10)[0], 'missing listener address')
            host, port = server.stdout.readline().strip().rsplit(':', 1)
            def fetch(path, verb='GET', body=None):
                conn = http.client.HTTPConnection(host, int(port), timeout=5)
                try:
                    conn.request(verb, path, body, {'Content-Type': 'application/json'} if body else {})
                    response = conn.getresponse()
                    self.assertEqual(response.status, 200)
                    return json.loads(response.read())
                finally:
                    conn.close()
            return fetch('/api/items', method, payload), fetch('/api/openapi.json')
        finally:
            server.kill()
            server.communicate(timeout=5)

    def test_nested_response_and_openapi_match_exact_selection(self):
        self.source.write_text(SOURCE.format(handler=GET))
        expected = self.responses(self.build('http', EXACT))
        self.assertEqual(expected[0], {'items': [{'name': 'one'}], 'archived': [{'year': 2020}]})
        self.assertIn('Display name from the catalog.', json.dumps(expected[1]['components']['schemas']))
        self.assertEqual(self.responses(self.build('http-graph', ROOTS)), expected)

    def test_typed_body_needs_parameter_annotation_record(self):
        self.source.write_text(SOURCE.format(handler=POST))
        data = {'items': [{'name': 'submitted'}], 'archived': [{'year': 1999}]}
        exact, _ = self.responses(self.build('http', EXACT + ['catalog::items::incoming']), 'POST', json.dumps(data))
        self.assertEqual(exact, data)
        graph = self.build('http-graph', ROOTS)
        self.assertNotEqual(graph.returncode, 0)
        self.assertIn('http-graph cannot read parameter annotations on /graph-test::catalog::items', graph.stderr)
        self.assertIn('use streaky/http-server::http', graph.stderr)
