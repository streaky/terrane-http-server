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

    def manifest(self, root, declarations=None, selected_root=None, *, extra_consumers=''):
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
{selection}{extra_consumers}''')

    def compile(self, root, action, label):
        return run_compiler([COMPILER, action, str(root)], label=label, cwd=root,
                            capture_output=True, text=True, timeout=COMPILER_TIMEOUT)

    def responses(self, built, requests, *arguments, cwd=None, raw=False):
        self.assertEqual(built.returncode, 0, built.stderr[-6000:])
        server = subprocess.Popen([built.stdout.strip().splitlines()[-1], *arguments],
                                  stdout=subprocess.PIPE, text=True, cwd=cwd)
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
                    if raw:
                        results.append((response.status, response.getheaders(), payload))
                    else:
                        results.append((response.status, json.loads(payload) if response.status == 200 else None))
                finally:
                    conn.close()
            return results
        finally:
            server.kill()
            server.communicate(timeout=5)

    def reject(self, root, source, message, *, origin=None):
        write_input(root / 'src/main.trn', source)
        result = self.compile(root, 'check', message)
        self.assertNotEqual(result.returncode, 0, result.stdout)
        position = r'\d+:\d+'
        if origin is not None:
            offset = source.index(origin)
            line = source.count('\n', 0, offset) + 1
            column = offset - source.rfind('\n', 0, offset)
            position = f'{line}:{column}'
        filename = re.escape(str(root / 'src/main.trn'))
        self.assertRegex(result.stderr, rf'(?m)^{filename}:{position}: error\[S2061\]:[^\n]*{re.escape(message)}')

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

    def test_two_roots_share_float_models_across_namespaces(self):
        root = self.workspace()
        self.manifest(root, selected_root='/router-test::weather', extra_consumers='''
[consumers.lab]
tool = "streaky/http-server::http"
root = "/router-test::lab"
args = ["--namespace", "generated/lab"]
''')
        write_input(root / 'src/main.trn', IMPORTS + '''from /core/process import arguments
from /streaky/http-server import application
from /generated/http-server import build-application as build-weather
from /generated/lab import build-application as build-lab

public class measurement
    reading float
    tolerance float32

@[http-application;]
class weather uses api
    @[post; '/weather']
    async function record measurement; incoming measurement
        return incoming

@[http-application;]
class lab uses api
    @[post; '/lab']
    async function record measurement; incoming measurement
        return incoming

function selected-application application;
    supplied = arguments;
    if supplied[0].text == 'lab'
        return build-lab; (instance lab;)
    return build-weather; (instance weather;)

async function main throws throwable;
    app = selected-application;
    listener = await listen-tcp; '127.0.0.1:0'
    print; listener.local-address
    await app.serve-listener; move listener

main
''')
        built = self.compile(root, 'build', 'two generated float codec namespaces')
        data = {'reading': 123456789.125, 'tolerance': 0.25}
        for name in ('weather', 'lab'):
            with self.subTest(root=name):
                path = '/' + name
                result, overflow, schema = self.responses(built, [
                    ('POST', path, json.dumps(data)), ('POST', path, '{"tolerance":1e40}'),
                    ('GET', '/openapi.json', None)], name)
                self.assertEqual(result, (200, data))
                self.assertEqual(overflow[0], 422)
                self.assertEqual(set(schema[1]['paths']), {path})

    def test_handler_models_with_the_same_short_name(self):
        root = self.workspace()
        self.manifest(root)
        source = AUTO.replace(HANDLERS, '''    @[post; '/current']
    async function current item; incoming item
        return incoming

    @[post; '/archived']
    async function archived archived-item; incoming archived-item
        return incoming
''')
        write_input(root / 'src/main.trn', source)
        current, archived, schema = self.responses(self.compile(root, 'build', 'qualified handler models'), [
            ('POST', '/api/a/current', '{"name":"new"}'), ('POST', '/api/a/archived', '{"year":1995}'),
            ('GET', '/api/openapi.json', None)])
        self.assertEqual(current, (200, {'name': 'new'}))
        self.assertEqual(archived, (200, {'year': 1995}))
        for path, field in [('current', 'name'), ('archived', 'year')]:
            operation = schema[1]['paths']['/api/a/' + path]['post']
            for body in (operation['requestBody'], operation['responses']['200']):
                ref = body['content']['application/json']['schema']['$ref']
                model = schema[1]['components']['schemas'][ref.split('/')[-1]]
                self.assertEqual(set(model['properties']), {field})

    def test_optional_collection_elements_rejected_at_field(self):
        root = self.workspace()
        self.manifest(root)
        for shape, reason in [('list of (archived-item|none)', 'list elements cannot be optional'),
                              ('map of string, (string|none)', 'map values cannot be optional')]:
            with self.subTest(shape=shape):
                source = AUTO.replace('(map of string, archived-item)|none = none', shape)
                self.reject(root, source, 'unsupported model field type: ' + reason, origin='details ')

    def test_openapi_path_depends_on_the_published_document(self):
        root = self.workspace()
        self.manifest(root)
        (root / 'public').mkdir(exist_ok=True)
        write_input(root / 'public/version.json', '{"version": 3}')
        source = IMPORTS + '''from /generated/http-server import build-application
from /streaky/http-server/annotations import api-documentation, static-directory

@[http-application; openapi = '/api']
class website
    @[mount; '/']
    function routes gateway;
        return instance gateway;

class gateway
    @[mount; '/vendor']
    function vendor partner;
        return instance partner;

    @[mount; '/assets']
    function files resources;
        return instance resources;

@[static-directory; path = '/data', directory = 'public']
class resources

@[api-documentation; title = 'Vendor API']
class partner uses api
    @[get; '/openapi.json']
    async function schema string;
        return 'vendor'

async function main throws throwable;
    app = build-application; (instance website;)
    listener = await listen-tcp; '127.0.0.1:0'
    print; listener.local-address
    await app.serve-listener; move listener

main
'''
        write_input(root / 'src/main.trn', source)
        built = self.compile(root, 'build', 'independent vendor and application documents')
        vendor, published, static = self.responses(built, [
            ('GET', '/vendor/openapi.json', None), ('GET', '/api/openapi.json', None),
            ('GET', '/assets/data/version.json', None)], cwd=root)
        self.assertEqual(vendor, (200, 'vendor'))
        self.assertEqual(published[1]['info']['title'], 'Vendor API')
        self.assertEqual(set(published[1]['paths']), {'/vendor/openapi.json'})
        self.assertEqual(static, (200, {'version': 3}))
        self.assertNotRegex(built.stderr, r'http-server\.trn:\d+:\d+: warning\[W4001\]')

        conflict = source.replace("@[mount; '/vendor']", "@[mount; '/api']")
        message = 'HTTP route conflicts with the application OpenAPI document'
        self.reject(root, conflict, message, origin='schema string;')
        hidden = conflict.replace('class partner uses api', '@[route-group; document = false]\nclass partner uses api')
        write_input(root / 'src/main.trn', hidden)
        result = self.responses(self.compile(root, 'build', 'no documented endpoints'),
                                [('GET', '/api/openapi.json', None)], cwd=root)
        self.assertEqual(result, [(200, 'vendor')])
        mixed = hidden.replace('class website\n', '''class website uses api
    @[get; '/status']
    async function status int;
        return 1

''')
        self.reject(root, mixed, message, origin='schema string;')

    def test_split_registrations_list_head_once_and_dispatch_explicit_handler(self):
        root = self.workspace()
        self.manifest(root)
        source = IMPORTS + '''from /core/process import arguments
from /core/time import clock, duration
from /generated/http-server import build-application
from /streaky/http-server/annotations import head
from /streaky/http-server/internal import incoming-request, wire-response, encoded-response

@[http-application;]
class website
    @[mount; '/split']
    function nested-get readers;
        return instance readers;

    @[mount; '/split']
    function nested-head metadata;
        return instance metadata;

    @[mount; '/']
    function root-head metadata;
        return instance metadata;

    @[mount; '/']
    function root-get readers;
        return instance readers;

class readers uses api
    @[get; '/x']
    async function read int;
        return 7

    @[get; '/other']
    async function other int;
        return 8

class metadata uses api
    @[head; '/x']
    async function describe string throws throwable;
        response = this.response
        if response != none
            response.set-status; 202
            response.set-header; 'x-head', 'explicit'
        return 'hidden'

    @[post; '/other']
    async function submit int;
        return 9

async function read-raw wire-response; _request incoming-request
    return encoded-response; 200, 'text/plain', 'raw'

async function head-raw wire-response; _request incoming-request
    return encoded-response; 203, 'text/plain', 'hidden'

async function shutdown none throws throwable;
    await clock::sleep; (duration::seconds; 60)
    return none

async function main throws throwable;
    app = build-application; (instance website;)
    app = app.route; 'GET', '/raw', read-raw
    app = app.route; 'HEAD', '/raw', head-raw
    app = app.route; 'HEAD', '/reverse', head-raw
    app = app.route; 'POST', '/reverse', read-raw
    app = app.route; 'GET', '/reverse', read-raw
    app = app.route; 'HEAD', '/other', head-raw
    app = app.route; 'PUT', '/other', read-raw
    argv = arguments;
    if argv[0].text == 'limited'
        app = app.with-connection-limit; 2
    listener = await listen-tcp; '127.0.0.1:0'
    print; listener.local-address
    if argv[0].text == 'graceful'
        await app.serve-listener-until; move listener, shutdown
        return
    await app.serve-listener; move listener

main
'''
        write_input(root / 'src/main.trn', source)
        built = self.compile(root, 'build', 'split GET and HEAD registrations')
        cases = [
            ('/split/x', ['GET', 'HEAD'], b'7', 202),
            ('/x', ['GET', 'HEAD'], b'7', 202),
            ('/raw', ['GET', 'HEAD'], b'raw', 203),
            ('/reverse', ['GET', 'HEAD', 'POST'], b'raw', 203),
            ('/split/other', ['GET', 'HEAD', 'POST'], b'8', 200),
            ('/other', ['GET', 'HEAD', 'POST', 'PUT'], b'8', 203),
        ]
        requests = [(verb, path, None) for path, *_ in cases for verb in ('TRACE', 'GET', 'HEAD')]
        requests.append(('GET', '/openapi.json', None))
        for mode in ('ordinary', 'limited', 'graceful'):
            replies = iter(self.responses(built, requests, mode, raw=True))
            for path, allowed, body, head_status in cases:
                rejected, get, head = next(replies), next(replies), next(replies)
                with self.subTest(mode=mode, path=path):
                    self.assertEqual(rejected[0], 405)
                    self.assertCountEqual(
                        [token.strip() for name, value in rejected[1] if name.lower() == 'allow'
                         for token in value.split(',')], allowed)
                    self.assertEqual((get[0], get[2]), (200, body))
                    self.assertEqual((head[0], head[2]), (head_status, b''))
                    if head_status == 202:
                        self.assertIn(('x-head', 'explicit'), [(k.lower(), v) for k, v in head[1]])
            status, _, payload = next(replies)
            self.assertEqual(status, 200)
            paths = json.loads(payload)['paths']
            for path in ('/split/x', '/x'):
                self.assertIn('get', paths[path])
                self.assertIn('head', paths[path])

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
            ("    @[mount; '/t/{tenant}']\n    function captured child;\n        return instance child;\n\n"
             "class child uses api\n    @[get; '/x']\n    async function index string;\n        return 'ok'\n",
             'HTTP mount prefixes cannot bind path parameters'),
            ("    @[get; '/item']\n    @[post; '/item']\n    async function item string;\n        return 'ok'\n",
             'HTTP handler requires exactly one endpoint annotation'),
            ("    @[mount; '/same']\n    function first child;\n        return instance child;\n\n"
             "    @[mount; '/same']\n    function second child;\n        return instance child;\n\n"
             "class child uses api\n    @[get; '/item']\n    async function item string;\n        return 'ok'\n",
             'duplicate HTTP method/path route'),
            ("    @[mount; '/child']\n    async function child-router child;\n        return instance child;\n\n"
             "class child uses api\n    @[get; '/']\n    async function index string;\n        return 'ok'\n",
             'HTTP mount requires a safe synchronous instance method without parameters or throws'),
            ("    @[mount; '/child']\n    function child-router child|none;\n        return none\n\n"
             "class child uses api\n    @[get; '/']\n    async function index string;\n        return 'ok'\n",
             'HTTP mount must return a concrete router class'),
            ("    @[mount; '/files']\n    function downloads child;\n        return instance child;\n\n"
             "@[route-group; custom-controller = true]\nclass child\n    name string\n",
             'custom-controller requires at least one annotated endpoint'),
        ]
        for source, message in cases:
            with self.subTest(message=message):
                self.reject(root, prefix + source + '\nfunction main int;\n    return 0\n', message)

        # Without any class in the result, selection fails before the HTTP tool runs.
        write_input(root / 'src/main.trn', prefix +
                    "    @[mount; '/child']\n    function child-router string;\n        return 'wrong'\n"
                    "\nfunction main int;\n    return 0\n")
        result = self.compile(root, 'check', 'scalar mount result')
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertRegex(result.stderr, r'error\[S2060\]:[^\n]*`/router-test::website::child-router` has no class in its result')

    def test_empty_mount_rejected_at_factory_even_with_other_routes(self):
        root = self.workspace()
        self.manifest(root)
        source = AUTO.replace('class website uses api\n', '''class website uses api
    @[mount; '/empty']
    function forgotten private-service;
        return instance private-service;

''')
        self.reject(root, source, 'HTTP mount target /router-test::private-service has no annotated endpoints',
                    origin='forgotten private-service;')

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
