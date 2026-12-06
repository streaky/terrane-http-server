"""Compare the experimental graph export with exact selection through the live API.

Run GraphSelection.test_nested_response_and_openapi_match_exact_selection directly
for live-only timings. Set TERRANE_HTTP_TEST_COLD=1 for fresh workspaces, or pass
--edit-item-name to this script to change only the default of the name field.
"""
from contextlib import contextmanager
import http.client
import json
import os
from pathlib import Path
import re
import select
import subprocess
import sys
import unittest

from compiler_steps import fixture_workspace, run_compiler, write_input

PACKAGE = Path(__file__).resolve().parents[2]
COMPILER = os.environ.get('TERRANE', 'terrane')
COMPILER_TIMEOUT = float(os.environ.get('TERRANE_CONSUMER_COMPILER_TIMEOUT', '1200'))
SUITE = 'class-graph'
PROJECTION_PROVIDER = 'projection-provider'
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
    name string = '{item_name}'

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


def app_source(handler, item_name='one'):
    return SOURCE.format(handler=handler, item_name=item_name)


@contextmanager
def app_workspace(name):
    with fixture_workspace(SUITE, name) as root:
        (root / 'src').mkdir(exist_ok=True)
        (root / 'archive').mkdir(exist_ok=True)
        write_input(root / 'archive/model.trn', "namespace archive\npublic class item\n    year int = 2020\n")
        yield root


class GraphSelection(unittest.TestCase):
    live_item_name = 'one'

    @classmethod
    def setUpClass(cls):
        # Live-only runs do not need the standalone generator or the relay.
        cls.generator_build = None

    def diagnostic_workspace(self):
        return self.enterContext(app_workspace('diagnostics'))

    def write_projection_relay(self, root):
        # Command consumers use exact selection. For graph rejections, let
        # Terrane project through a real exported tool that forwards unchanged
        # to the standalone generator. Keep its sources outside the app's
        # namespaces and its build cache separate from the app's own .trn.
        provider = root / PROJECTION_PROVIDER
        (provider / 'src').mkdir(parents=True, exist_ok=True)
        write_input(provider / 'src/main.trn', "namespace graph-fixture/projection\npublic constant witness = 0\n")
        write_input(provider / 'package.toml', '''package = "graph-fixture/projection"
artifact = "library"
[namespaces]
"graph-fixture/projection" = "src"
[consumer-tools.forward]
path = "relay/package.toml"
selection = "class-graph"
''')
        relay = provider / 'relay'
        (relay / 'src').mkdir(parents=True, exist_ok=True)
        write_input(relay / 'package.toml', '''package = "graph-relay"
artifact = "executable"
prelude = false
[namespaces]
graph-relay = "src"
''')
        write_input(relay / 'src/main.trn', '''namespace graph-relay
function main;
    rust
        use std::os::unix::process::CommandExt as _;
        let executable = std::env::args_os().nth(1).expect("missing HTTP generator path");
        let error = std::process::Command::new(executable).exec();
        panic!("cannot execute HTTP generator: {error}");
''')

    def generator_command(self, root):
        cls = type(self)
        if cls.generator_build is None:
            cls.generator_build = run_compiler(
                [COMPILER, 'build', str(PACKAGE / 'consumer')], label='HTTP generator for graph diagnostics',
                cwd=root, capture_output=True, text=True, timeout=COMPILER_TIMEOUT)
        built = cls.generator_build
        self.assertEqual(built.returncode, 0, built.stderr)
        return built.stdout.strip().splitlines()[-1]

    def check(self, root, names, label, *, graph=False):
        generator = json.dumps(self.generator_command(root))
        if graph:
            self.write_projection_relay(root)
            consumer = f'tool = "graph-fixture/projection::forward"\nargs = [{generator}]'
            dependencies = f'[terrane-dependencies.graph-fixture.projection]\npath = "{PROJECTION_PROVIDER}"\n'
        else:
            consumer = f'command = {generator}'
            dependencies = ''
        return self.compile_app(root, 'check', names, consumer, label, dependencies)

    def build(self, root, tool, names, label):
        return self.compile_app(root, 'build', names, f'tool = "streaky/http-server::{tool}"', label)

    def compile_app(self, root, action, names, consumer, label, dependencies=''):
        write_input(root / 'package.toml', f'''package = "graph-test"
artifact = "executable"
[namespaces]
graph-test = "src"
archive = "archive"
[terrane-dependencies.streaky.http-server]
path = {json.dumps(os.path.relpath(PACKAGE, root))}
{dependencies}[consumers.http]
{consumer}
declarations = {json.dumps([name if name.startswith('/') else '/graph-test::' + name for name in names])}
''')
        return run_compiler([COMPILER, action, str(root)], label=label, cwd=root,
                            capture_output=True, text=True, timeout=COMPILER_TIMEOUT)

    def assert_rejected_at(self, root, result, prefix, name, message):
        source_path = root / 'src/main.trn'
        source = source_path.read_text(encoding='utf-8')
        start = source.index(prefix + name) + len(prefix)
        line = 1 + source.count('\n', 0, start)
        column = start - source.rfind('\n', 0, start)
        self.assertNotEqual(result.returncode, 0, result.stdout)
        diagnostic = f'{source_path}:{line}:{column}: error[S2061]: {message}'
        self.assertRegex(result.stderr, rf'(?m)^{re.escape(diagnostic)}$')

    def responses(self, built, *requests):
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
            return tuple(fetch(*request) for request in requests)
        finally:
            server.kill()
            server.communicate(timeout=5)

    def test_nested_response_and_openapi_match_exact_selection(self):
        # Mount POST in the same app but outside the GET OpenAPI document, so
        # parity still compares the complete unfiltered document.
        hidden_post = "\n\n@[route-group; prefix = '/api', document = false]\nclass submission uses api\n" + POST
        data = {'items': [{'name': 'submitted'}], 'archived': [{'year': 1999}], 'related': [{'year': 1980}]}
        get_requests = (('/api/items',), ('/api/openapi.json',))
        with app_workspace('exact-live') as root:
            write_input(root / 'src/main.trn', app_source(GET + hidden_post, self.live_item_name))
            names = EXACT + ['problem', 'submission', 'submission::items', 'submission::items::incoming']
            exact = self.build(root, 'http', names, 'exact GET and typed POST app')
            body, openapi, posted = self.responses(exact, *get_requests, ('/api/items', 'POST', json.dumps(data)))
        self.assertEqual(posted, data)
        self.assertEqual(body, {'items': [{'name': self.live_item_name}], 'archived': [{'year': 2020}], 'related': None})
        self.assertIn('Display name from the catalog.', json.dumps(openapi['components']['schemas']))
        with app_workspace('graph-live') as root:
            write_input(root / 'src/main.trn', app_source(GET, self.live_item_name))
            graph = self.build(root, 'http-graph', ROOTS + ['problem'], 'graph GET app')
            self.assertEqual(self.responses(graph, *get_requests), (body, openapi))
        responses = openapi['paths']['/api/items']['get']['responses']
        schemas = openapi['components']['schemas']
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
        root = self.diagnostic_workspace()
        write_input(root / 'src/main.trn', app_source(POST))
        graph = self.check(root, ROOTS, 'graph parameter annotation rejection', graph=True)
        self.assert_rejected_at(root, graph, 'async function ', 'items',
                                'http-graph cannot read parameter annotations on /graph-test::catalog::items; '
                                'use streaky/http-server::http and select the parameter declarations')

    def test_ambiguous_handler_result(self):
        handler = """    @[endpoint; path = '/items']
    async function items item;
        return instance item;"""
        root = self.diagnostic_workspace()
        write_input(root / 'src/main.trn', app_source(handler))
        for tool, names in [('http', EXACT), ('http-graph', ROOTS)]:
            with self.subTest(tool=tool):
                result = self.check(root, names, f'{tool} ambiguous handler result', graph=tool == 'http-graph')
                self.assert_rejected_at(root, result, 'async function ', 'items',
                                        'ambiguous short model name in HTTP handler result: item')

    def test_ambiguous_body_model(self):
        root = self.diagnostic_workspace()
        handler = POST.replace('incoming page', 'incoming item').replace('return incoming', 'return instance page;')
        write_input(root / 'src/main.trn', app_source(handler))
        result = self.check(root, EXACT + ['catalog::items::incoming'], 'exact ambiguous body model')
        self.assert_rejected_at(root, result, 'async function ', 'items',
                                'ambiguous short model name in HTTP body parameter: item')

    def test_optional_collection_elements_rejected_at_field(self):
        root = self.diagnostic_workspace()
        for shape, message in [('list of (archived-item|none)', 'list elements cannot be optional'),
                               ('map of string, (string|none)', 'map values cannot be optional')]:
            with self.subTest(shape=shape):
                source = app_source(GET).replace('(map of string, archived-item)|none = none', shape)
                write_input(root / 'src/main.trn', source)
                result = self.check(root, ROOTS + ['problem'], f'graph rejects {shape}', graph=True)
                self.assert_rejected_at(root, result, '    ', 'details', f'unsupported model field type: {message}')


if __name__ == '__main__':
    if '--edit-item-name' in sys.argv:
        sys.argv.remove('--edit-item-name')
        GraphSelection.live_item_name = 'two'
    unittest.main()
