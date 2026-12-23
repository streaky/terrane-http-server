"""Exercise application-root selection with real builds and HTTP requests.

Run: python packages/http-server/tests/integration/test_class_graph.py -v
"""
import http.client
import json
import os
from pathlib import Path
import re
import select
import subprocess
import unittest

from compiler_steps import fixture_workspace, run_compiler, write_input

PACKAGE = Path(__file__).resolve().parents[2]
COMPILER = os.environ.get('TERRANE', 'terrane')
COMPILER_TIMEOUT = float(os.environ.get('TERRANE_CONSUMER_COMPILER_TIMEOUT', '1200'))

IMPORTS = '''namespace router-test
from /core/collections import list, map
from /core/errors import throwable
from /core/networking import listen-tcp
from /streaky/http-server import api
from /streaky/http-server/annotations import http-application, mount, route-group, endpoint, get, post, query, body, response-model, response-schema
from /archive import item as archived-item
'''
MODELS = '''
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
'''
HANDLERS = '''    @[get; '/items']
    @[response-schema; status = 200, schema = page]
    @[response-schema; status = 404, schema = archived-item]
    @[response-schema; status = 409, schema = problem]
    async function items page;
        result = instance page;
        result.items.append; (instance item;)
        result.archived.append; (instance archived-item;)
        return result

    @[post; '/items']
    async function submit page; incoming page
        return incoming

    @[get; '/lookup/{number}']
    async function lookup int; number int, extra int = 2
        return number + extra
'''
AUTO = IMPORTS + '''from /generated/http-server import build-application
''' + MODELS + '''
class private-service
    hidden string = 'not a schema'

@[http-application; openapi = '/api']
class website uses api
    private service private-service = instance private-service;

    @[mount; '/api/a']
    function first catalog;
        return instance catalog;

    @[mount; '/api/b']
    function second catalog;
        return instance catalog;

class catalog uses api
''' + HANDLERS + '''
@[route-group;]
class unused uses api
    @[get; '/not-mounted']
    async function hidden string;
        return 'hidden'

async function main throws throwable;
    app = build-application; (instance website;)
    listener = await listen-tcp; '127.0.0.1:0'
    print; listener.local-address
    await app.serve-listener; move listener

main
'''
EXACT = IMPORTS + '''from /streaky/http-server import create-application
from /generated/http-server import mount-annotated
''' + MODELS + '''
@[route-group; prefix = '/api/a']
class catalog uses api
''' + HANDLERS.replace("@[get; '/items']", "@[endpoint; path = '/items']").replace(
    "@[post; '/items']", "@[endpoint; method = 'POST', path = '/items']").replace(
    "incoming page", "@[body;] incoming page").replace(
    "@[get; '/lookup/{number}']", "@[endpoint; path = '/lookup/{number}']").replace(
    "number int, extra int = 2", "@[path;] number int, @[query;] extra int = 2") + '''
async function main throws throwable;
    app = mount-annotated; (create-application;)
    listener = await listen-tcp; '127.0.0.1:0'
    print; listener.local-address
    await app.serve-listener; move listener

main
'''
EXACT = EXACT.replace('endpoint, get, post, query, body,', 'endpoint, get, post, path, query, body,')
EXACT_DECLARATIONS = [
    'catalog', 'catalog::items', 'catalog::submit', 'catalog::submit::incoming',
    'catalog::lookup', 'catalog::lookup::number', 'catalog::lookup::extra',
    'page', 'page::items', 'page::archived', 'page::related', 'item', 'item::name',
    'problem', 'problem::details', '/archive::item', '/archive::item::year',
]


class RouterSelection(unittest.TestCase):
    def workspace(self):
        root = self.enterContext(fixture_workspace('router-root', 'shared'))
        (root / 'src').mkdir(exist_ok=True)
        (root / 'archive').mkdir(exist_ok=True)
        write_input(root / 'archive/model.trn', 'namespace archive\npublic class item\n    year int = 2020\n')
        return root

    def manifest(self, root, declarations=None, selected_root=None):
        selection = ''
        if declarations is not None:
            names = [name if name.startswith('/') else '/router-test::' + name for name in declarations]
            selection = 'declarations = ' + json.dumps(names) + '\n'
        if selected_root is not None:
            selection += 'root = ' + json.dumps(selected_root) + '\n'
        write_input(root / 'package.toml', f'''package = "router-test"
artifact = "executable"
[namespaces]
router-test = "src"
archive = "archive"
[terrane-dependencies.streaky.http-server]
path = {json.dumps(os.path.relpath(PACKAGE, root))}
[consumers.http]
tool = "streaky/http-server::http"
{selection}''')

    def compile(self, root, action, label):
        return run_compiler([COMPILER, action, str(root)], label=label, cwd=root,
                            capture_output=True, text=True, timeout=COMPILER_TIMEOUT)

    def responses(self, built, requests):
        self.assertEqual(built.returncode, 0, built.stderr[-6000:])
        server = subprocess.Popen([built.stdout.strip().splitlines()[-1]], stdout=subprocess.PIPE, text=True)
        try:
            self.assertTrue(select.select([server.stdout], [], [], 10)[0], 'missing listener address')
            host, port = server.stdout.readline().strip().rsplit(':', 1)
            results = []
            for method, path, body in requests:
                conn = http.client.HTTPConnection(host, int(port), timeout=5)
                try:
                    conn.request(method, path, body, {'Content-Type': 'application/json'} if body else {})
                    response = conn.getresponse()
                    payload = response.read()
                    results.append((response.status, json.loads(payload) if response.status == 200 else None))
                finally:
                    conn.close()
            return results
        finally:
            server.kill()
            server.communicate(timeout=5)

    def reject(self, root, source, message):
        write_input(root / 'src/main.trn', source)
        result = self.compile(root, 'check', message)
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn(message, result.stderr)
        self.assertRegex(result.stderr, re.escape(str(root / 'src/main.trn')) + r':\d+:\d+:')

    def test_rooted_routes_exact_parity_and_warm_membership(self):
        root = self.workspace()
        data = {'items': [{'name': 'submitted'}], 'archived': [{'year': 1999}], 'related': [{'year': 1980}]}
        requests = [('GET', '/api/a/items', None), ('POST', '/api/a/items', json.dumps(data)),
                    ('GET', '/api/a/lookup/7', None), ('GET', '/api/a/lookup/7?extra=5', None),
                    ('GET', '/api/a/openapi.json', None)]
        self.manifest(root, EXACT_DECLARATIONS)
        write_input(root / 'src/main.trn', EXACT)
        exact = self.responses(self.compile(root, 'build', 'exact selection'), requests)
        self.assertEqual([r[0] for r in exact], [200] * len(requests))
        self.assertEqual(exact[1][1], data)
        self.assertEqual((exact[2][1], exact[3][1]), (9, 12))

        self.manifest(root)
        write_input(root / 'src/main.trn', AUTO)
        auto_requests = requests[:-1] + [('GET', '/api/openapi.json', None),
            ('GET', '/api/b/items', None), ('GET', '/api/b/lookup/7', None),
            ('GET', '/not-mounted', None)]
        auto = self.responses(self.compile(root, 'build', 'application root'), auto_requests)
        self.assertEqual(auto[:4], exact[:4])
        self.assertEqual(auto[5], exact[0])
        self.assertEqual(auto[6], exact[2])
        self.assertEqual(auto[7][0], 404)
        exact_schema, schema = exact[4][1], auto[4][1]
        self.assertEqual(auto[4][0], 200)
        self.assertEqual(set(schema['paths']), {'/api/a/items', '/api/a/lookup/{number}',
                                                '/api/b/items', '/api/b/lookup/{number}'})
        first = schema['paths']['/api/a/items']['get']
        second = schema['paths']['/api/b/items']['get']
        self.assertNotEqual(first['operationId'], second['operationId'])
        self.assertEqual(first['responses'], exact_schema['paths']['/api/a/items']['get']['responses'])
        schemas = schema['components']['schemas']
        self.assertIn('Display name from the catalog.', json.dumps(schemas))
        self.assertNotIn('private-service', json.dumps(schemas))
        problem_ref = first['responses']['409']['content']['application/json']['schema']['$ref']
        problem_fields = schemas[problem_ref.split('/')[-1]]['properties']
        self.assertIn('details', problem_fields)

        added = "    @[get; '/new']\n    async function added string;\n        return 'new'\n\n"
        edited = AUTO.replace('class catalog uses api\n', 'class catalog uses api\n' + added)
        write_input(root / 'src/main.trn', edited)
        new = self.responses(self.compile(root, 'build', 'add endpoint without manifest edit'),
                             [('GET', '/api/a/new', None), ('GET', '/api/openapi.json', None)])
        self.assertEqual(new[0], (200, 'new'))
        self.assertIn('/api/a/new', new[1][1]['paths'])
        self.assertIn('/api/b/new', new[1][1]['paths'])
        write_input(root / 'src/main.trn', AUTO)
        removed = self.responses(self.compile(root, 'build', 'remove endpoint without manifest edit'),
                                 [('GET', '/api/a/new', None), ('GET', '/api/openapi.json', None)])
        self.assertEqual(removed[0][0], 404)
        self.assertNotIn('/api/a/new', removed[1][1]['paths'])
        self.assertNotIn('/api/b/new', removed[1][1]['paths'])

    def test_custom_transport_and_schema_share_one_mount(self):
        root = self.workspace()
        self.manifest(root)
        source = IMPORTS + '''from /generated/http-server import build-application, openapi-json
from /streaky/http-server import controller
from /streaky/http-server/internal import routes, http-method, incoming-request, wire-response, encoded-response

@[http-application; openapi = '/api']
class website
    @[mount; '/api']
    function downloads transfers;
        return instance transfers;

@[route-group; custom-controller = true]
class transfers implements controller
    @[get; '/download', operation-id = 'readDownload']
    async function download int;
        return 42

    async function deliver wire-response; request incoming-request
        value = await this.download;
        return encoded-response; 200, 'application/json', ('[' + value + ']')

    consuming function routes routes; registered routes
        return registered.endpoint; (instance http-method::get;), '/download', this.deliver

async function main throws throwable;
    schema = (openapi-json;).replace; 'HTTP API', 'Downloads'
    app = build-application; (instance website;), move schema
    listener = await listen-tcp; '127.0.0.1:0'
    print; listener.local-address
    await app.serve-listener; move listener

main
'''
        write_input(root / 'src/main.trn', source)
        download, original, published = self.responses(
            self.compile(root, 'build', 'custom controller and schema'),
            [('GET', '/api/download', None), ('GET', '/download', None), ('GET', '/api/openapi.json', None)])
        self.assertEqual(download, (200, [42]))
        self.assertEqual(original[0], 404)
        self.assertEqual(published[0], 200)
        self.assertEqual(published[1]['info']['title'], 'Downloads')
        self.assertEqual(published[1]['paths']['/api/download']['get']['operationId'], 'readDownload')
        self.manifest(root, ['transfers', 'transfers::download'])
        self.reject(root, source, 'custom-controller requires application-root selection')

    def test_invalid_router_graphs(self):
        root = self.workspace()
        self.manifest(root)
        prefix = IMPORTS + '\n@[http-application;]\nclass website uses api\n'
        cases = [
            ("    @[mount; '/loop']\n    function loop website;\n        return instance website;\n",
             'HTTP mount cycle'),
            ("    @[mount; '/same']\n    function first child;\n        return instance child;\n\n"
             "    @[mount; '/same']\n    function second child;\n        return instance child;\n\n"
             "class child uses api\n    @[get; '/item']\n    async function item string;\n        return 'ok'\n",
             'duplicate HTTP method/path route'),
            ("    @[mount; '/child']\n    async function child-router child;\n        return instance child;\n\n"
             "class child uses api\n    @[get; '/']\n    async function index string;\n        return 'ok'\n",
             'HTTP mount requires a safe synchronous instance method without parameters or throws'),
            ("    @[mount; '/child']\n    function child-router string;\n        return 'wrong'\n",
             'HTTP mount must return a concrete router class'),
            ("    @[mount; '/files']\n    function downloads child;\n        return instance child;\n\n"
             "@[route-group; custom-controller = true]\nclass child\n    name string\n",
             'custom-controller requires at least one annotated endpoint'),
        ]
        for source, message in cases:
            with self.subTest(message=message):
                self.reject(root, prefix + source + '\nfunction main int;\n    return 0\n', message)

    def test_default_schema_and_explicit_root_selection(self):
        root = self.workspace()
        source = AUTO.replace("@[http-application; openapi = '/api']", '@[http-application;]')
        source = source.replace(
            'async function main throws throwable;',
            "@[http-application;]\nclass another uses api\n    @[get; '/other']\n"
            "    async function other string;\n        return 'other'\n\n"
            'async function main throws throwable;')
        self.manifest(root, selected_root='/router-test::website')
        write_input(root / 'src/main.trn', source)
        results = self.responses(self.compile(root, 'build', 'select one application root'),
                                 [('GET', '/openapi.json', None), ('GET', '/other', None)])
        self.assertEqual(results[0][0], 200)
        self.assertIn('/api/a/items', results[0][1]['paths'])
        self.assertEqual(results[1][0], 404)
        self.manifest(root)
        result = self.compile(root, 'check', 'ambiguous application roots')
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn('root', result.stderr.lower())


if __name__ == '__main__':
    unittest.main()
