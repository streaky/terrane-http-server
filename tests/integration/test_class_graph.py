"""Compare the experimental graph export with exact selection through the live API."""
import http.client
import json
import os
from pathlib import Path
import re
import select
import subprocess
import tempfile
import unittest

PACKAGE = Path(__file__).resolve().parents[2]
SOURCE = '''namespace graph-test
from /core/collections import list, map
from /core/errors import throwable
from /core/networking import listen-tcp
from /streaky/http-server import api, create-application
from /streaky/http-server/annotations import route-group, endpoint, body, response-model, response-schema
from /generated/http-server import mount-annotated
from /archive import item as archived-item

public class item
    @[doc; Display name from the catalog.]
    name string = 'one'

public class page
    items list of item = list;
    archived list of archived-item = list;
    related (list of archived-item)|none = none

@[response-model;]
public class problem
    details (map of string, archived-item)|none = none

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
    @[response-schema; status = 200, schema = page]
    @[response-schema; status = 404, schema = archived-item]
    @[response-schema; status = 409, schema = problem]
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

    def build(self, tool, names, command='build'):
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
        return subprocess.run([os.getenv('TERRANE', 'terrane'), command, str(self.root)], cwd=self.root,
                              capture_output=True, text=True, timeout=1200)

    def assert_rejected_at(self, result, prefix, name, message):
        source = self.source.read_text()
        start = source.index(prefix + name) + len(prefix)
        line = 1 + source.count('\n', 0, start)
        column = start - source.rfind('\n', 0, start)
        self.assertNotEqual(result.returncode, 0, result.stdout)
        location = f'{self.source}:{line}:{column}: error[S2061]:'
        self.assertRegex(result.stderr, rf'(?m)^{re.escape(location)}[^\n]*{re.escape(message)}')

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
        expected = self.responses(self.build('http', EXACT + ['problem']))
        self.assertEqual(expected[0], {'items': [{'name': 'one'}], 'archived': [{'year': 2020}], 'related': None})
        self.assertIn('Display name from the catalog.', json.dumps(expected[1]['components']['schemas']))
        self.assertEqual(self.responses(self.build('http-graph', ROOTS + ['problem'])), expected)
        responses = expected[1]['paths']['/api/items']['get']['responses']
        schemas = expected[1]['components']['schemas']
        def response_ref(status):
            return responses[status]['content']['application/json']['schema']['$ref']
        fields = schemas[response_ref('200').split('/')[-1]]['properties']
        archived = response_ref('404')
        self.assertEqual(archived, fields['archived']['items']['$ref'])
        self.assertNotEqual(archived, fields['items']['items']['$ref'])
        array, null = fields['related']['anyOf']
        self.assertEqual((array['items']['$ref'], null), (archived, {'type': 'null'}))
        mapping, null = schemas[response_ref('409').split('/')[-1]]['properties']['details']['anyOf']
        self.assertEqual((mapping['additionalProperties']['$ref'], null), (archived, {'type': 'null'}))

    def test_typed_body_needs_parameter_annotation_record(self):
        self.source.write_text(SOURCE.format(handler=POST))
        data = {'items': [{'name': 'submitted'}], 'archived': [{'year': 1999}], 'related': [{'year': 1980}]}
        exact, _ = self.responses(self.build('http', EXACT + ['catalog::items::incoming']), 'POST', json.dumps(data))
        self.assertEqual(exact, data)
        graph = self.build('http-graph', ROOTS, 'check')
        self.assert_rejected_at(graph, 'async function ', 'items',
                                'http-graph cannot read parameter annotations on /graph-test::catalog::items')
        self.assertIn('use streaky/http-server::http', graph.stderr)

    def test_ambiguous_handler_result(self):
        handler = """    @[endpoint; path = '/items']
    async function items item;
        return instance item;"""
        self.source.write_text(SOURCE.format(handler=handler))
        for tool, names in [('http', EXACT), ('http-graph', ROOTS)]:
            with self.subTest(tool=tool):
                self.assert_rejected_at(self.build(tool, names, 'check'), 'async function ', 'items',
                                        'ambiguous short model name in HTTP handler result: item')

    def test_ambiguous_body_model(self):
        self.source.write_text(SOURCE.format(handler=POST.replace('incoming page', 'incoming item')
                                                  .replace('return incoming', 'return instance page;')))
        result = self.build('http', EXACT + ['catalog::items::incoming'], 'check')
        self.assert_rejected_at(result, 'async function ', 'items',
                                'ambiguous short model name in HTTP body parameter: item')

    def test_optional_collection_elements_rejected_at_field(self):
        for shape, message in [('list of (archived-item|none)', 'list elements cannot be optional'),
                               ('map of string, (string|none)', 'map values cannot be optional')]:
            with self.subTest(shape=shape):
                source = SOURCE.format(handler=GET).replace('(map of string, archived-item)|none = none',
                                                            shape)
                self.source.write_text(source)
                self.assert_rejected_at(self.build('http-graph', ROOTS + ['problem'], 'check'),
                                        '    ', 'details', message)


if __name__ == '__main__':
    unittest.main()
