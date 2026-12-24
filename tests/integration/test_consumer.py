"""Consumer diagnostics through real Terrane package preparation.

Run: python packages/http-server/tests/integration/test_consumer.py
"""
from pathlib import Path
import http.client
import json
import os
import re
import select
import subprocess
import socket
import sys
import unittest
import time
import textwrap
from xml.etree import ElementTree
import yaml

from compiler_steps import fixture_workspace, run_compiler, write_input


PACKAGE = Path(__file__).resolve().parents[2]
COMPILER = os.environ.get("TERRANE", "terrane")
# Includes first-use HTTP and nested template host-tool builds.
COMPILER_TIMEOUT = float(os.environ.get("TERRANE_CONSUMER_COMPILER_TIMEOUT", "1200"))
VARIANT_ADAPTER = Path(__file__).with_name("consumer_variants.py").resolve()
BATCH_PENDING = ".fixture-diagnostics.json"
REJECTION_IMPORTS = (
    "namespace http-annotation-test\n"
    "from /streaky/http-server/annotations import endpoint, path, query, body\n"
    "from /streaky/http-server import api as http-api\n"
)
REJECTION_MAIN = "\nfunction main int;\n    return 0\n"


class ConsumerDiagnosticsTests(unittest.TestCase):

    _consumer_build = None

    def application_workspace(self, name):
        directory = self.enterContext(fixture_workspace("consumer", name))
        (directory / "src").mkdir(exist_ok=True)
        return directory

    def consumer_command(self):
        cls = type(self)
        if cls._consumer_build is None:
            # Command-based fixtures share the native generator's application role.
            generator = PACKAGE / "consumer"
            cls._consumer_build = run_compiler(
                [str(COMPILER), "build", str(generator)],
                label="HTTP annotation generator", capture_output=True, text=True, timeout=COMPILER_TIMEOUT,
            )
        built = cls._consumer_build
        self.assertEqual(built.returncode, 0, built.stderr)
        return built.stdout.strip().splitlines()[-1]

    def fixture_manifest(self, directory, *, executable=False):
        return [
            'package = "http-annotation-test"',
            *(['artifact = "executable"'] if executable else []),
            '[namespaces]',
            'http-annotation-test = "src"',
            '[terrane-dependencies.streaky.http-server]',
            f'path = "{os.path.relpath(PACKAGE, directory)}"',
        ]

    def consumer_config(self, name, selections, *adapter_args, namespace=None):
        executable = self.consumer_command()
        config = [f"[consumers.{name}]"]
        if adapter_args:
            config += [
                "command = " + json.dumps(sys.executable),
                "args = " + json.dumps([str(VARIANT_ADAPTER), executable, *adapter_args]),
            ]
        else:
            config.append("command = " + json.dumps(executable))
            if namespace:
                config.append("args = " + json.dumps(["--namespace", namespace]))
        config.append("declarations = " + json.dumps([
            item if item.startswith("/") else "/http-annotation-test::" + item
            for item in selections
        ]))
        return config

    def check_fixture(self, consumer_configs, written, *, other_source=None):
        with fixture_workspace("consumer", "diagnostics") as directory:
            src = directory / "src"
            src.mkdir(exist_ok=True)
            pending = directory / BATCH_PENDING
            controller = src / "other/controller.trn"

            def remove_other_source():
                controller.unlink(missing_ok=True)
                if controller.parent.is_dir():
                    controller.parent.rmdir()

            # Recover scratch state left by an interrupted check before invoking Terrane.
            pending.unlink(missing_ok=True)
            try:
                if other_source is None:
                    remove_other_source()
                else:
                    controller.parent.mkdir(exist_ok=True)
                    write_input(controller, other_source)
                manifest = self.fixture_manifest(directory) + consumer_configs
                write_input(directory / "package.toml", "\n".join(manifest))
                source_path = src / "main.trn"
                write_input(source_path, written)
                result = run_compiler([str(COMPILER), "check", str(directory)],
                    label=self._testMethodName, capture_output=True, text=True, timeout=COMPILER_TIMEOUT)
                return result, source_path
            finally:
                pending.unlink(missing_ok=True)
                if other_source is not None:
                    remove_other_source()

    def check(self, source, selections, origin=None, code="S2061", class_bound=True, message=None, *, other_source=None):
        if class_bound and not re.search(r"(?m)^class ", source):
            lines = source.splitlines(keepends=True)
            imports = "".join(line for line in lines if line.startswith("from "))
            body = "".join(line for line in lines if not line.startswith("from "))
            source = (imports + "from /streaky/http-server/annotations import route-group\n"
                "@[route-group;]\nclass api uses http-api\n" + textwrap.indent(body, "    "))
            selections = ["api"] + ["api::" + name for name in selections]
            if origin is not None:
                origin = "api::" + origin
        consumer_configs = self.consumer_config("http", selections)
        written = REJECTION_IMPORTS + source + REJECTION_MAIN
        result, source_path = self.check_fixture(consumer_configs, written, other_source=other_source)
        self.assertNotEqual(result.returncode, 0, result.stdout)
        if code == "S2061":
            self.assert_consumer_diagnostic(result.stderr, source_path, written, origin, message)
        else:
            self.assertIn(code, result.stderr)
            if message is not None:
                self.assertIn(message, result.stderr)

    def assert_consumer_diagnostic(self, stderr, source_path, source, origin, message, line_offset=0):
        self.assertIsNotNone(origin, "Consumer diagnostics need an expected declaration origin")
        parts = origin.split("::")
        function = parts[-2] if len(parts) == 3 else parts[-1]
        parameter = parts[-1] if len(parts) == 3 else ""
        declaration = re.search(r"\b(?:function|class) (" + re.escape(function) + r")\b", source)
        self.assertIsNotNone(declaration)
        offset = declaration.start(1)
        if parameter:
            signature_end = source.index("\n", offset)
            selected = re.search(r"\b" + re.escape(parameter) + r"\s+", source[declaration.end():signature_end])
            self.assertIsNotNone(selected)
            offset = declaration.end() + selected.start()
        line = line_offset + source.count("\n", 0, offset) + 1
        column = offset - source.rfind("\n", 0, offset)
        expected = rf"(?m)^{re.escape(str(source_path))}:{line}:{column}: error\[S2061\]:"
        if message is not None:
            expected += r"[^\n]*" + re.escape(message)
        self.assertRegex(stderr, expected,
            "Consumer failure must report the expected diagnostic at the declaration under test")

    def check_variants(self, cases, selections, origin, *, imports=""):
        """Compile independent exact selections together; None origin targets the group."""
        consumer_configs = []
        sources = [REJECTION_IMPORTS + "from /streaky/http-server/annotations import route-group\n" + imports]
        line_offset = sources[0].count("\n")
        expected = []
        cases = list(cases)
        for index, (params, body, message) in enumerate(cases):
            group = f"case{index:03}"
            if origin is None:
                source = body + f"class {group}\n"
            else:
                source = f"@[route-group;]\nclass {group} uses http-api\n" + textwrap.indent(body, "    ")
            scoped = [group] + [f"{group}::{item}" for item in selections]
            consumer_configs += self.consumer_config(group, scoped, "collect", BATCH_PENDING, str(len(cases)))
            expected.append((params, source, f"{group}::{origin}" if origin else group, message, line_offset))
            # Track each case's starting line in the shared fixture source.
            sources.append(source)
            line_offset += source.count("\n")
        result, source_path = self.check_fixture(consumer_configs, "".join(sources) + REJECTION_MAIN)
        self.assertNotEqual(result.returncode, 0, result.stdout)
        for params, source, scoped_origin, message, line_offset in expected:
            with self.subTest(**params):
                self.assert_consumer_diagnostic(result.stderr, source_path, source,
                    scoped_origin, message, line_offset)

    def test_duplicate_method_path(self):
        self.check("from /streaky/http-server/annotations import route-group\n"
            "@[route-group;]\nclass api uses http-api\n"
            "    @[endpoint; path = '/same']\n    async function first string;\n        return 'a'\n"
            "    @[endpoint; path = '/same']\n    async function second string;\n        return 'b'\n",
            ["api", "api::first", "api::second"], origin="api::second")

    def test_duplicate_method_path_across_manual_groups(self):
        self.check("from /streaky/http-server/annotations import route-group\n"
            "@[route-group; prefix = '/api', manual = true]\nclass first-api uses http-api\n"
            "    @[endpoint; path = '/same']\n    async function first string;\n        return 'a'\n"
            "@[route-group; prefix = '/api', manual = true]\nclass second-api uses http-api\n"
            "    @[endpoint; path = '/same']\n    async function repeated-route string;\n        return 'b'\n",
            ["first-api", "first-api::first", "second-api", "second-api::repeated-route"],
            origin="second-api::repeated-route", message="duplicate HTTP method/path route")

    def test_manual_mount_name_conflicts_with_mount_annotated(self):
        self.check("from /streaky/http-server/annotations import route-group\n"
            "@[route-group; manual = true]\nclass annotated uses http-api\n"
            "    @[endpoint; path = '/value']\n    async function value string;\n        return 'ok'\n",
            ["annotated", "annotated::value"], origin="annotated",
            message="manual HTTP route-group mount name conflicts with mount-annotated")

    def test_duplicate_manual_mount_name_across_namespaces(self):
        other_source = textwrap.dedent("""\
            namespace http-annotation-test/other
            from /streaky/http-server import api as http-api
            from /streaky/http-server/annotations import route-group
            @[route-group; prefix = '/other', manual = true]
            class controller uses http-api
            """)
        self.check("from /streaky/http-server/annotations import route-group\n"
            "@[route-group; manual = true]\nclass controller uses http-api\n"
            "    @[endpoint; path = '/value']\n    async function value string;\n        return 'ok'\n",
            ["/http-annotation-test/other::controller", "controller", "controller::value"],
            origin="controller", message="duplicate manual HTTP route-group mount name",
            other_source=other_source)

    def test_invalid_response_schema_declarations(self):
        cases = (
            ("status = -1", "HTTP response schema status must be between 200 and 599"),
            ("status = 199", "HTTP response schema status must be between 200 and 599"),
            ("status = 600", "HTTP response schema status must be between 200 and 599"),
            ("status = 422, schema = string, shape = 'object'",
             "HTTP response schema shape must be single, array, or map"),
            ("status = 422, schema = string, content-type = 'application/xml'",
             "HTTP response schema content-type must be application/json, text/plain, or text/html"),
            ("status = 422, shape = 'array'",
             "bodyless HTTP response schemas cannot specify a shape or content-type"),
            ("status = 422, content-type = 'application/json'",
             "bodyless HTTP response schemas cannot specify a shape or content-type"),
            ("status = 204, schema = string", "HTTP response status cannot carry a body: 204"),
            ("status = 205, schema = string", "HTTP response status cannot carry a body: 205"),
            ("status = 304, schema = string", "HTTP response status cannot carry a body: 304"),
            ("status = 422, schema = int, content-type = 'text/plain'",
             "text HTTP response schemas must use a single string"),
            ("status = 422, schema = string, shape = 'array', content-type = 'text/html'",
             "text HTTP response schemas must use a single string"),
        )
        self.check_variants((
            ({"fields": fields}, "@[endpoint; path = '/value']\n"
                f"@[response-schema; {fields}]\n"
                "async function value string;\n    return 'ok'\n", message)
            for fields, message in cases
        ), ["value"], "value",
            imports="from /streaky/http-server/annotations import response-schema\n")

    def test_mismatched_200_response_schema(self):
        cases = (
            ("schema = string, content-type = 'text/html'", "string", "'ok'",
             "HTTP 200 schema content-type must match the endpoint content-type"),
            ("schema = string", "none", "none",
             "HTTP 200 schema does not match the bodyless result"),
            ("schema = int", "string", "'ok'", "HTTP 200 schema does not match the handler result"),
            ("schema = string, shape = 'array'", "string", "'ok'",
             "HTTP 200 schema does not match the handler result"),
            ("schema = none", "string", "'ok'", "HTTP 200 schema does not match the handler result"),
        )
        self.check_variants((
            ({"fields": fields, "result": result}, "@[endpoint; path = '/value']\n"
                f"@[response-schema; status = 200, {fields}]\n"
                f"async function value {result};\n    return {expression}\n", message)
            for fields, result, expression, message in cases
        ), ["value"], "value",
            imports="from /streaky/http-server/annotations import response-schema\n")

    def test_200_response_schema_rejects_a_different_model(self):
        self.check(textwrap.dedent("""\
            from /streaky/http-server/annotations import response-schema, route-group
            class actual-item
                amount int = 0
            class declared-item
                amount int = 0
            @[route-group;]
            class api uses http-api
                @[endpoint; path = '/value']
                @[response-schema; status = 200, schema = declared-item]
                async function value actual-item;
                    return instance actual-item;
            """),
            ["actual-item", "declared-item", "api", "api::value"], origin="api::value",
            message="HTTP 200 schema does not match the handler result")

    def test_invalid_query_schema_type(self):
        schema_message = (
            "HTTP query schema-type requires a string parameter and string, integer, number, or boolean schema"
        )
        cases = (
            ("integer", "int", schema_message),
            ("array", "string", schema_message),
            ("integer", "string = '1'", "HTTP query schema-type cannot override a string default"),
        )
        self.check_variants((
            ({"schema_type": schema_type, "parameter_type": parameter_type},
                "@[endpoint; path = '/value']\n"
                f"async function value string; @[query; schema-type = '{schema_type}'] term {parameter_type}\n"
                "    return 'ok'\n", message)
            for schema_type, parameter_type, message in cases
        ), ["value", "value::term"], "value::term")

    def test_optional_string_query_requires_explicit_none_default(self):
        self.check_variants((
            ({"default": default}, "@[endpoint; path = '/value']\n"
                f"async function value string; @[query;] term string|none{default}\n"
                "    return 'ok'\n", "optional HTTP string queries must declare a default of none")
            for default in ("", " = 'present'")
        ), ["value", "value::term"], "value::term")

    def test_missing_selected_parameter(self):
        self.check("from /streaky/http-server/annotations import route-group\n"
            "@[route-group;]\nclass api uses http-api\n"
            "    @[endpoint; path = '/search']\n    async function search string; @[query;] term string\n        return term\n",
            ["api", "api::search"], origin="api::search")

    def test_unbound_path_placeholder(self):
        self.check("from /streaky/http-server/annotations import route-group\n"
            "@[route-group;]\nclass api uses http-api\n"
            "    @[endpoint; path = '/items/{id}']\n    async function item string;\n        return 'item'\n",
            ["api", "api::item"], origin="api::item")

    def test_free_endpoint_handler_is_rejected(self):
        self.check("@[endpoint; path = '/free']\nasync function item string;\n    return 'item'\n",
            ["item"], origin="item", class_bound=False)

    def test_static_endpoint_handler_is_rejected(self):
        self.check("from /streaky/http-server/annotations import route-group\n"
            "@[route-group;]\nclass api uses http-api\n"
            "    @[endpoint; path = '/static']\n    static async function item string;\n        return 'item'\n",
            ["api", "api::item"], origin="api::item")

    def test_route_group_requires_api_context_fields(self):
        self.check("from /streaky/http-server/annotations import route-group\n"
            "@[route-group;]\nclass api\n"
            "    @[endpoint; path = '/value']\n    async function value int;\n        return 1\n",
            ["api", "api::value"], origin="api")

    def test_reserved_schema_route(self):
        self.check("from /streaky/http-server/annotations import route-group\n"
            "@[route-group;]\nclass api uses http-api\n"
            "    @[endpoint; path = '/openapi.json']\n    async function schema string;\n        return 'schema'\n",
            ["api", "api::schema"], origin="api::schema",
            message="/openapi.json is reserved for the generated OpenAPI document")

    def test_exact_route_group_prefix_cannot_capture_parameters(self):
        self.check("from /streaky/http-server/annotations import route-group\n"
            "@[route-group; prefix = '/t/{tenant}']\nclass api uses http-api\n"
            "    @[endpoint; path = '/x']\n    async function value string;\n        return 'ok'\n",
            ["api", "api::value"], origin="api", message="HTTP route-group prefixes cannot bind path parameters")

    def test_conflicting_parameter_transports(self):
        self.check("from /streaky/http-server/annotations import route-group\n"
            "@[route-group;]\nclass api uses http-api\n"
            "    @[endpoint; path = '/items/{id}']\n    async function item int; @[path;] @[query;] id int\n        return id\n",
            ["api", "api::item", "api::item::id"], origin="api::item::id")

    def test_runtime_query_default(self):
        self.check("from /streaky/http-server/annotations import route-group\n"
            "function fallback int;\n    return 3\n@[route-group;]\nclass api uses http-api\n"
            "    @[endpoint; path = '/items']\n"
            "    async function item int; @[query;] count int = (fallback;)\n        return count\n",
            ["api", "api::item", "api::item::count"], code="T0006")

    def test_duplicate_operation_id(self):
        self.check("@[endpoint; path = '/first', operation-id = 'same']\nasync function first string;\n    return 'a'\n@[endpoint; path = '/second', operation-id = 'same']\nasync function second string;\n    return 'b'\n", ["first", "second"], origin="second")

    def test_explicit_operation_id_rejected_for_multi_method_endpoint(self):
        self.check("from /streaky/http-server/annotations import route-group\n"
            "@[route-group;]\nclass api uses http-api\n"
            "    @[endpoint; path = '/value', method = 'GET|HEAD', operation-id = 'value']\n"
            "    async function value int;\n        return 1\n",
            ["api", "api::value"], origin="api::value")

    def test_synchronous_handler_rejected(self):
        self.check("@[endpoint; path = '/sync']\nfunction sync string;\n    return 'sync'\n", ["sync"], origin="sync")

    def test_unsupported_query_type(self):
        self.check("@[endpoint; path = '/values']\nasync function values string; @[query;] ratio float\n    return 'values'\n", ["values", "values::ratio"], origin="values::ratio")

    def test_invalid_method(self):
        self.check("@[endpoint; path = '/trace', method = 'TRACE']\nasync function trace string;\n    return 'trace'\n", ["trace"], origin="trace")

    def test_multi_method_sets_reject_duplicate_and_empty_methods(self):
        self.check_variants((
            ({"methods": methods}, f"@[endpoint; path = '/value', method = '{methods}']\n"
                "async function value int;\n    return 1\n", None)
            for methods in ("GET|GET", "GET|", "|HEAD", "GET||HEAD")
        ), ["value"], "value")

    def test_malformed_response_example_is_rejected(self):
        self.check("from /streaky/http-server/annotations import response-example\n"
            "@[endpoint; path = '/example']\n@[response-example; value = '{broken']\n"
            "async function example string;\n    return 'ok'\n", ["example"], origin="example")

    def test_duplicate_response_example_names_are_rejected(self):
        self.check("from /streaky/http-server/annotations import response-example\n"
            "@[endpoint; path = '/example']\n@[response-example; value = 'null']\n"
            "@[response-example; value = '1']\nasync function example string;\n    return 'ok'\n",
            ["example"], origin="example")

    def test_default_response_format_must_be_enabled(self):
        self.check("from /streaky/http-server/annotations import route-group\n"
            "from /core/collections import list\n"
            "@[route-group; response-formats = (list; 'yaml'), default-response-format = 'json']\n"
            "class api\n    @[endpoint; path = '/example']\n"
            "    async function example string;\n        return 'ok'\n",
            ["api", "api::example"], origin="api")

    def test_unreferenced_route_group_policy_is_validated_at_the_class(self):
        policies = (
            "response-formats = (list; 'yaml'), default-response-format = 'json'",
            "response-formats = (list; 'json', 'json')",
            "response-formats = (list; 'unsupported')",
        )
        self.check_variants((
            ({"policy": policy}, f"@[route-group; {policy}]\n", None)
            for policy in policies
        ), [], None, imports="from /core/collections import list\n")

    def test_invalid_request_body_format_policies_are_rejected(self):
        self.check_variants((
            ({"formats": formats}, "@[endpoint; path = '/token']\n"
                f"async function token document-value; @[body; formats = {formats}] value document-value\n"
                "    return value\n", None)
            for formats in ("(list;)", "(list; 'form', 'form')", "(list; 'yaml')")
        ), ["token", "token::value"], "token::value",
            imports="from /core/collections import list\nfrom /core/documents import document-value\n")

    def test_explicit_empty_response_formats_are_rejected_at_the_class(self):
        self.check("from /streaky/http-server/annotations import route-group\n"
            "from /core/collections import list\n"
            "@[route-group; response-formats = (list;)]\nclass api\n",
            ["api"], origin="api")

    def test_multiple_api_documentation_owners_are_rejected(self):
        self.check("from /streaky/http-server/annotations import api-documentation\n"
            "@[api-documentation;]\n@[endpoint; path = '/first']\n"
            "async function first string;\n    return 'first'\n"
            "@[api-documentation;]\n@[endpoint; path = '/second']\n"
            "async function second string;\n    return 'second'\n",
            ["first", "second"], origin="second")

    def test_document_wide_info_ownership_encoding_and_overview_precedence(self):
        directory = self.application_workspace("openapi-info")
        title = 'Café "catalog" \\ API'
        version = "2026.10-preview"
        overview = "# API overview\n\n```console\ncurl /api/value\n```\n\n@returns This belongs to the overview."
        overview_doc = "@[doc;\n" + "\n".join(
            "    " + line if line else "" for line in overview.splitlines()
        ) + "\n]\n"
        override = "**Custom overview**\n\nUse the documented request examples."
        def literal(value):
            escaped = (value.replace("\\", "\\\\").replace('"', '\\"')
                .replace("\n", "\\n").replace("\r", "\\r").replace("\t", "\\t")
                .replace("\0", "\\0").replace("{", "{{").replace("}", "}}"))
            return '"' + escaped + '"'

        base_annotation = (
            "@[api-documentation; title = " + literal(title)
            + ", version = " + literal(version)
        )
        variants = [
            ("default", "", {"title": "HTTP API", "version": "1.0.0"}),
            ("overview", base_annotation + "]",
                {"title": title, "version": version, "description": overview}),
            ("override", base_annotation + ", description = " + literal(override) + "]",
                {"title": title, "version": version, "description": override}),
        ]
        manifest = self.fixture_manifest(directory, executable=True)
        source = ["""namespace http-annotation-test
from /streaky/http-server/annotations import api-documentation, route-group, endpoint
from /streaky/http-server import api as http-api, create-application
from /core/process import arguments
from /core/errors import throwable
"""]
        controllers = []
        for name, annotation, _ in variants:
            group = f"{name}-api"
            namespace = "generated/http-server" if not annotation else f"generated/http-server-{name}"
            manifest += self.consumer_config(name, [group, f"{group}::value"],
                                             namespace=namespace if annotation else None)
            source.append(f"from /{namespace} import mount-annotated as mount-{name}\n")
            controllers.append(
                "\n" + overview_doc + (annotation + "\n" if annotation else "")
                + f"@[route-group; prefix = '/api']\nclass {group} uses http-api\n"
                "    @[endpoint; path = '/value']\n"
                "    async function value string;\n        return 'ready'\n"
            )
        source += controllers
        source.append("""
async function main throws throwable;
    supplied = arguments;
    variant = supplied[1].text
    app = create-application;
    if variant == 'overview'
        app = mount-overview; move app
    else if variant == 'override'
        app = mount-override; move app
    else
        app = mount-default; move app
    app = app.with-address; supplied[0].text
    await app.serve;
main
""")
        write_input(directory / "package.toml", "\n".join(manifest))
        write_input(directory / "src/main.trn", "".join(source))
        built = run_compiler([str(COMPILER), "build", str(directory)],
            label="all OpenAPI info variants", capture_output=True, text=True, timeout=COMPILER_TIMEOUT)
        self.assertEqual(built.returncode, 0, built.stderr)
        executable = built.stdout.strip().splitlines()[-1]
        for name, annotation, expected_info in variants:
            with self.subTest(variant=name, annotation=annotation):
                with socket.socket() as reservation:
                    reservation.bind(("127.0.0.1", 0))
                    port = reservation.getsockname()[1]
                server = subprocess.Popen([executable, f"127.0.0.1:{port}", name],
                    stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
                try:
                    deadline = time.monotonic() + 10
                    while True:
                        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                        try:
                            connection.request("GET", "/api/openapi.json")
                            with connection.getresponse() as response:
                                self.assertEqual(response.status, 200)
                                self.assertEqual(json.loads(response.read())["info"], expected_info)
                            break
                        except OSError:
                            if time.monotonic() >= deadline or server.poll() is not None:
                                raise
                            time.sleep(0.05)
                        finally:
                            connection.close()
                finally:
                    server.terminate()
                    try:
                        server.communicate(timeout=5)
                    except subprocess.TimeoutExpired:
                        server.kill()
                        server.communicate()

    def test_compose_injected_groups_and_publish_enabled_operations(self):
        manual = ["read-api", "read-api::value", "write-api", "write-api::write",
            "write-api::extra", "hidden-api", "hidden-api::hidden"]
        automatic = ["legacy-api", "legacy-api::legacy", "root-api", "root-api::root"]
        def write_selection(directory, declarations):
            manifest = self.fixture_manifest(directory, executable=True) + [
                '[consumers.http]',
                'tool = "streaky/http-server::http"',
                "declarations = " + json.dumps(["/http-annotation-test::" + item for item in declarations]),
            ]
            write_input(directory / "package.toml", "\n".join(manifest))
            write_input(directory / "src/main.trn", source)

        source = """namespace http-annotation-test
from /streaky/http-server import api, create-application
from /streaky/http-server/annotations import route-group, endpoint
from /generated/http-server import mount-annotated, mount-read-api, mount-write-api, mount-hidden-api, publish-openapi
from /core/networking import listen-tcp
from /core/process import arguments
from /core/errors import throwable

@[route-group; prefix = '/v1', manual = true]
class read-api uses api
    private message string

    function construct; message string
        this.message = message

    @[endpoint; path = '/value']
    async function value string;
        return this.message

@[route-group; prefix = '/v1', manual = true]
class write-api uses api
    @[endpoint; method = 'POST', path = '/value']
    async function write string;
        return 'posted'

    @[endpoint; path = '/extra']
    async function extra string;
        return 'extra'

@[route-group; prefix = '/v1', manual = true, document = false]
class hidden-api uses api
    @[endpoint; path = '/hidden']
    async function hidden string;
        return 'hidden'

@[route-group; prefix = '/legacy']
class legacy-api uses api
    @[endpoint; path = '/legacy']
    async function legacy string;
        return 'legacy'

@[route-group;]
class root-api uses api
    @[endpoint; path = '/root']
    async function root string;
        return 'root'

async function main throws throwable;
    supplied = arguments;
    mode = supplied[0].text
    app = create-application;
    if mode == 'manual-first'
        app = mount-read-api; move app, (instance read-api; 'injected')
    app = mount-annotated; move app
    if mode != 'manual-first'
        app = mount-read-api; move app, (instance read-api; 'injected')
    app = mount-hidden-api; move app, (instance hidden-api;)
    if mode == 'enabled'
        app = mount-write-api; move app, (instance write-api;)
    if mode != 'unpublished'
        app = publish-openapi; move app
    app = app.with-connection-limit; 8
    listener = await listen-tcp; '127.0.0.1:0'
    print; listener.local-address
    await app.serve-listener; move listener

main
"""
        directory = self.application_workspace("composed-groups")
        write_selection(directory, manual + automatic)
        built = run_compiler([str(COMPILER), "build", str(directory)],
            label="composed route groups", capture_output=True, text=True, timeout=COMPILER_TIMEOUT)
        self.assertEqual(built.returncode, 0, built.stderr)
        generated_warning = r"(?m)^.*generated/http/http-server\.trn:\d+:\d+: warning\["
        self.assertNotRegex(built.stderr, generated_warning)
        automatic_paths = {"/legacy/legacy": {"get"}, "/root": {"get"}}
        for mode in ("enabled", "disabled", "manual-first", "unpublished"):
            with self.subTest(mode=mode):
                server = subprocess.Popen([built.stdout.strip().splitlines()[-1], mode],
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
                try:
                    readable, _, _ = select.select([server.stdout], [], [], 10)
                    self.assertTrue(readable, "Server did not report its bound address")
                    host, port = server.stdout.readline().strip().rsplit(":", 1)
                    def request(path, method="GET"):
                        connection = http.client.HTTPConnection(host, int(port), timeout=5)
                        try:
                            connection.request(method, path)
                            response = connection.getresponse()
                            body = response.read()
                            if response.getheader("Content-Type") == "application/json":
                                body = json.loads(body)
                            return response.status, body
                        finally:
                            connection.close()
                    self.assertEqual(request("/v1/value"), (200, "injected"))
                    self.assertEqual(request("/v1/hidden"), (200, "hidden"))
                    self.assertEqual(request("/root"), (200, "root"))
                    self.assertEqual(request("/v1/openapi.json")[0], 404)
                    status, legacy = request("/legacy/openapi.json")
                    self.assertEqual(status, 200)
                    self.assertEqual({path: set(operations) for path, operations in legacy["paths"].items()},
                        automatic_paths)
                    status, schema = request("/openapi.json")
                    self.assertEqual(status, 200)
                    expected = dict(automatic_paths)
                    if mode != "unpublished":
                        expected["/v1/value"] = {"get"}
                    if mode == "enabled":
                        self.assertEqual(request("/v1/value", "POST"), (200, "posted"))
                        self.assertEqual(request("/v1/extra"), (200, "extra"))
                        expected["/v1/value"].add("post")
                        expected["/v1/extra"] = {"get"}
                    else:
                        self.assertEqual(request("/v1/value", "POST")[0], 405)
                        self.assertEqual(request("/v1/extra")[0], 404)
                    self.assertEqual({path: set(operations) for path, operations in schema["paths"].items()},
                        expected)
                finally:
                    server.terminate()
                    try:
                        server.communicate(timeout=5)
                    except subprocess.TimeoutExpired:
                        server.kill()
                        server.communicate()

        # Checking a different selection must not replace the native fixture's generated inputs.
        manual_directory = self.application_workspace("manual-only-groups")
        write_selection(manual_directory, manual)
        checked = run_compiler([str(COMPILER), "check", str(manual_directory)],
            label="manual-only route groups", capture_output=True, text=True, timeout=COMPILER_TIMEOUT)
        self.assertEqual(checked.returncode, 0, checked.stderr)
        self.assertNotRegex(checked.stderr, generated_warning)

    def test_all_supported_methods_and_scalar_responses(self):
        directory = self.application_workspace("scalar-responses")
        handlers = [
            "read", "create", "replace", "change", "remove", "head-read", "head-scalar",
            "method-options", "echo-model", "echo-model::value", "failing-handler",
            "throwing-success", "created", "redirect", "empty", "denied", "unknown-error", "custom-error",
            "invalid-code", "invalid-header", "override-content-type", "final-continue",
            "final-upgrade", "nonfinite-model", "nonfinite-model::single", "tampered-error",
            "quoted-default", "quoted-default::label", "head-metadata",
            "unicode-length", "unicode-length::length",
        ]
        declarations = ["handlers"] + ["handlers::" + name for name in handlers] + [
            "handlers::optional-result", "handlers::optional-result::present",
            "data-model", "tree-node", "data-model::nickname", "data-model::selected",
            "xml-api", "xml-api::value", "xml-api::nothing", "xml-api::failure",
            "xml-api::denied", "xml-api::invalid-xml", "xml-api::model", "xml-api::model::value",
            "legacy-api", "legacy-api::value", "json-api", "json-api::value",
            "yaml-api", "yaml-api::value", "text-api", "text-api::denied",
            "form-api", "form-api::echo", "form-api::echo::value",
        ]
        write_input(directory / "package.toml", '\n'.join([
            'package = "http-annotation-test"',
            'artifact = "executable"',
            '[namespaces]',
            'http-annotation-test = "src"',
            '[terrane-dependencies.streaky.http-server]',
            f'path = "{os.path.relpath(PACKAGE, directory)}"',
            '[consumers.http]',
            'tool = "streaky/http-server::http"',
            'declarations = [' + ', '.join(json.dumps("/http-annotation-test::" + name)
                for name in declarations) + ']',
        ]))
        write_input(directory / "src/main.trn", r"""namespace http-annotation-test
from /streaky/http-server/annotations import endpoint, body, query, route-group, response-example, api-documentation
from /streaky/http-server import api, response-context, create-application, http-error
from /generated/http-server import mount-annotated
from /core/process import arguments
from /core/collections import list
from /core/errors import throwable, coercion-error
from /core/documents import document-value, document-map-entries, make-document-none, make-document-string, make-document-map

@[doc; This declaration documentation must not override an explicit empty overview.]
@[api-documentation; title = 'Integration fixture', version = '2026.10', description = '']
@[route-group; prefix = '/xml', response-formats = (list; 'yaml', 'xml'), default-response-format = 'xml']
class xml-api uses api
    @[endpoint; path = '/value', operation-id = 'xmlValue']
    @[response-example; value = '"<café & units>"']
    async function value string;
        return '<café & units>'

    @[endpoint; path = '/nothing']
    @[response-example; value = 'null']
    async function nothing document-value;
        return make-document-none;

    @[endpoint; path = '/failure']
    async function failure string throws throwable;
        throw coercion-error

    @[endpoint; path = '/denied']
    async function denied string throws throwable;
        response = this.response
        if response != none
            response.vary; 'Origin'
        throw http-error; 404, 'not found'

    @[endpoint; path = '/invalid-xml']
    async function invalid-xml document-value throws throwable;
        fields = instance document-map-entries;
        fields.append; 'bad key', (make-document-string; 'cannot become an XML element')
        document = make-document-map; fields
        if document.failed
            throw coercion-error
        return document.value

    @[endpoint; method = 'POST', path = '/model']
    async function model data-model; @[body;] value data-model
        return value

@[route-group; prefix = '/form']
class form-api uses api
    @[endpoint; method = 'POST', path = '/echo']
    async function echo document-value; @[body; formats = (list; 'json', 'form')] value document-value
        return value

@[route-group; prefix = '/yaml', response-formats = (list; 'yaml', 'xml')]
class yaml-api uses api
    @[endpoint; path = '/value']
    async function value string;
        return 'yaml-default'

@[route-group; prefix = '/legacy']
class legacy-api uses api
    @[endpoint; path = '/value']
    async function value int;
        return 7

@[route-group; prefix = '/json', response-formats = (list; 'json')]
class json-api uses api
    @[endpoint; path = '/value']
    async function value int;
        return 7

class tree-node
    name string
    children list of tree-node

class data-model
    active bool = true
    ratio float = 1.5
    small float32 = 0.5
    @[doc; Optional display name supplied by the caller.]
    nickname string|none
    values list of int16
    count uint8 = 7
    children list of tree-node
    @[doc; Optional selected node; null means no node was chosen.]
    selected tree-node|none
    related list of (tree-node)|none
    private internal string = 'not-public'

@[route-group;]
class handlers uses api
    @[endpoint; path = '/optional']
    async function optional-result none|string; @[query;] present bool = false
        if present
            return 'present'
        return none
    function controls response-context throws coercion-error;
        response = this.response
        if response != none
            return response
        throw coercion-error

    @[endpoint; path = '/models', method = 'POST']
    async function echo-model data-model; @[body;] value data-model
        return value

    @[endpoint; path = '/nonfinite-model']
    async function nonfinite-model data-model; @[query;] single bool = false
        value = instance data-model;
        if single
            zero float64 = 0.0
            nan = zero / zero
            value.small = nan.coerce; float32
        else
            zero float64 = 0.0
            value.ratio = 1.0 / zero
        return value

    @[endpoint; path = '/method']
    async function read int;
        return 7
    @[endpoint; path = '/method', method = 'POST']
    async function create int;
        return 8
    @[endpoint; path = '/method', method = 'PUT']
    async function replace bool;
        return true
    @[endpoint; path = '/method', method = 'PATCH']
    async function change bool;
        return false
    @[endpoint; path = '/method', method = 'DELETE']
    async function remove string;
        return 'deleted'
    @[endpoint; path = '/method', method = 'HEAD', content-type = 'text/plain']
    async function head-read string throws throwable;
        response = this.controls;
        response.set-status; 202
        response.set-header; 'x-head', 'explicit'
        return 'hidden'

    @[endpoint; path = '/head-scalar', method = 'HEAD']
    async function head-scalar bool;
        return true

    @[endpoint; path = '/unknown-length', method = 'HEAD']
    async function head-metadata none throws throwable;
        response = this.controls;
        response.set-status; 200
        response.set-content-type; 'text/plain'
        return none

    @[endpoint; path = '/method', method = 'OPTIONS']
    async function method-options none throws throwable;
        response = this.controls;
        response.set-header; 'allow', 'GET, POST, PUT, PATCH, DELETE, HEAD, OPTIONS'
        return none

    @[endpoint; path = '/failure', content-type = 'text/html']
    async function failing-handler string throws throwable;
        throw coercion-error

    @[endpoint; path = '/throwing-success']
    async function throwing-success string throws throwable;
        return 'still works'

    @[endpoint; path = '/unicode-length', content-type = 'text/plain']
    async function unicode-length string throws throwable; @[query;] length int = 21
        response = this.controls;
        response.set-content-length; length
        return 'café é 👩‍💻'

    @[endpoint; path = '/created', summary = "A \"quoted\" café\nand a backslash \\"]
    async function created document-value throws throwable;
        entries = instance document-map-entries;
        entries.append; 'value', (make-document-string; "say \"hello\" \\ café\n\t")
        payload = make-document-map; entries
        if payload.failed
            throw coercion-error
        response = this.controls;
        response.set-status; 201
        response.set-header; 'location', '/created/1'
        response.add-header; 'set-cookie', 'first=1'
        response.add-header; 'set-cookie', 'second=2'
        return payload.value

    @[doc;
        An explicit redirect with a documentation example.
        ````terrane
        @returns This marker is code, not response documentation.
        ```
        ````
          ~~~console
        @returns This tilde-fenced marker is also code.
          ~~~
        ```inline```
        @returns The empty redirect body; follow the Location header.
    ]
    @[endpoint; path = '/redirect', content-type = 'text/plain']
    @[response-example; value = '""']
    async function redirect string throws throwable;
        response = this.controls;
        response.redirect; '/method', 307
        return ''

    @[endpoint; path = '/empty']
    async function empty none;
        return none

    @[endpoint; path = '/override-content-type', content-type = 'text/plain']
    async function override-content-type string throws throwable;
        response = this.controls;
        response.set-header; 'Content-Type', 'application/json'
        response.set-header; 'cOnTeNt-TyPe', 'application/problem+json'
        response.set-content-type; 'application/vnd.example+json'
        return 'content type'

    @[endpoint; path = '/final-100']
    async function final-continue none throws throwable;
        response = this.controls;
        response.set-status; 100
        return none

    @[endpoint; path = '/final-101']
    async function final-upgrade none throws throwable;
        response = this.controls;
        response.set-status; 101
        return none

    @[endpoint; path = '/denied']
    async function denied string throws throwable;
        throw http-error; 403

    @[endpoint; path = '/unknown-error']
    async function unknown-error string throws throwable;
        throw http-error; 599

    @[endpoint; path = '/custom-error']
    async function custom-error document-value throws throwable;
        entries = instance document-map-entries;
        entries.append; 'detail', (make-document-string; "No café \"seat\"\nleft")
        payload = make-document-map; entries
        if payload.failed
            throw coercion-error
        response = this.controls;
        response.set-status; 409
        response.set-header; 'x-error', 'capacity'
        return payload.value

    @[endpoint; path = '/invalid-code']
    async function invalid-code string throws throwable;
        response = this.controls;
        response.set-status; 999
        return 'must not escape'

    @[endpoint; path = '/invalid-header']
    async function invalid-header string throws throwable;
        response = this.controls;
        response.set-header; 'x-invalid', "a\r\nb"
        return 'must not escape'

    @[endpoint; path = '/tampered-error']
    async function tampered-error string throws throwable;
        error = instance http-error; 403
        error.message = 'not-json'
        throw error

    @[endpoint; path = '/quoted-default']
    async function quoted-default string; @[query;] label string = "say \"hello\" \\ café\n\t"
        return label

@[route-group; prefix = '/text']
class text-api uses api
    @[endpoint; path = '/denied']
    async function denied string throws throwable;
        throw http-error; 401

async function main throws throwable;
    app = create-application;
    app = mount-annotated; app
    supplied = arguments;
    address = supplied[0].text
    app = app.with-address; address
    await app.serve;

main
""")
        build = run_compiler([str(COMPILER), "build", str(directory)],
            label="supported methods and scalar responses", capture_output=True, text=True, timeout=COMPILER_TIMEOUT)
        self.assertEqual(build.returncode, 0, build.stderr)
        with socket.socket() as reservation:
            reservation.bind(("127.0.0.1", 0))
            port = reservation.getsockname()[1]
        executable = directory / ".trn/build/application/artifacts/debug/terrane_program"
        process = subprocess.Popen([str(executable), f"127.0.0.1:{port}"], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        try:
            deadline = time.monotonic() + 10
            while True:
                try:
                    with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                        break
                except OSError:
                    if process.poll() is not None or time.monotonic() >= deadline:
                        process.kill()
                        process.wait()
                        self.fail("Method fixture did not start: " + process.stderr.read().decode())
                    time.sleep(0.05)
            def request(method, path, body=None, status=200, content_type="application/json",
                        response_type="application/json"):
                connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                try:
                    connection.request(method, path, body=body, headers={"Content-Type": content_type})
                    response = connection.getresponse()
                    self.assertEqual(response.status, status)
                    self.assertEqual(response.getheader("Content-Type"), response_type)
                    payload = response.read()
                    return json.loads(payload) if response_type == "application/json" else payload
                finally:
                    connection.close()
            expected = {"GET": 7, "POST": 8, "PUT": True, "PATCH": False, "DELETE": "deleted"}
            for method, value in expected.items():
                with self.subTest(method=method):
                    actual = request(method, "/method")
                    self.assertIs(type(actual), type(value))
                    self.assertEqual(actual, value)
            self.assertEqual(request("GET", "/throwing-success"), "still works")
            connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            try:
                connection.request("GET", "/failure")
                response = connection.getresponse()
                self.assertEqual(response.status, 500)
                self.assertNotIn(b"coercion-error", response.read())
            finally:
                connection.close()
            self.assertEqual(request("GET", "/method"), 7)
            def raw_request(path, headers=None, method="GET", body=None):
                connection = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                try:
                    connection.request(method, path, body=body, headers=headers or {})
                    response = connection.getresponse()
                    return response.status, response.getheaders(), response.read()
                finally:
                    connection.close()
            for path, allowed in (("/method", [*expected, "HEAD", "OPTIONS"]),
                                  ("/head-scalar", ["HEAD"]), ("/optional", ["GET", "HEAD"])):
                with self.subTest(disallowed_at=path):
                    status, headers, _ = raw_request(path, method="TRACE")
                    self.assertEqual(status, 405)
                    self.assertCountEqual(
                        [token.strip() for name, value in headers if name.lower() == "allow"
                         for token in value.split(",")], allowed)
            status, headers, payload = raw_request("/method", method="HEAD")
            self.assertEqual((status, payload), (202, b""))
            self.assertEqual(dict(headers)["x-head"], "explicit")
            status, headers, payload = raw_request("/head-scalar", method="HEAD")
            self.assertEqual((status, payload), (200, b""))
            self.assertEqual(dict(headers)["content-type"], "application/json")
            status, headers, payload = raw_request("/unknown-length", method="HEAD")
            self.assertEqual((status, payload), (200, b""))
            self.assertEqual(dict(headers)["content-type"], "text/plain")
            self.assertNotIn("content-length", dict(headers))
            status, headers, payload = raw_request("/optional")
            self.assertEqual((status, payload), (204, b""))
            status, headers, payload = raw_request("/optional?present=true")
            self.assertEqual((status, payload), (200, b'"present"'))
            status, headers, payload = raw_request("/method", method="OPTIONS")
            self.assertEqual((status, payload), (204, b""))
            self.assertEqual(dict(headers)["allow"], "GET, POST, PUT, PATCH, DELETE, HEAD, OPTIONS")
            unicode_body = "café é 👩‍💻".encode("utf-8")
            status, headers, payload = raw_request("/unicode-length")
            self.assertEqual((status, payload), (200, unicode_body))
            self.assertEqual(dict(headers)["content-length"], str(len(unicode_body)))
            self.assertEqual(raw_request("/unicode-length?length=8")[0], 500)
            status, headers, payload = raw_request("/created")
            self.assertEqual(status, 201)
            self.assertEqual(dict(headers)["content-type"], "application/json")
            self.assertEqual(dict(headers)["location"], "/created/1")
            self.assertEqual([value for name, value in headers if name.lower() == "set-cookie"], ["first=1", "second=2"])
            special = 'say "hello" \\ café\n\t'
            self.assertEqual(json.loads(payload), {"value": special})
            status, headers, payload = raw_request("/redirect")
            self.assertEqual(status, 307)
            self.assertEqual(dict(headers)["location"], "/method")
            self.assertEqual(payload, b"")
            status, _, payload = raw_request("/empty")
            self.assertEqual((status, payload), (204, b""))
            status, headers, payload = raw_request("/override-content-type")
            self.assertEqual((status, payload), (200, b"content type"))
            self.assertEqual([value for name, value in headers if name.lower() == "content-type"],
                             ["application/vnd.example+json"])
            for path, code, body in [("/denied", 403, b"Forbidden"),
                                     ("/unknown-error", 599, b"HTTP error"),
                                     ("/text/denied", 401, b"Unauthorized")]:
                with self.subTest(path=path):
                    status, _, payload = raw_request(path)
                    self.assertEqual((status, payload), (code, body))
            status, headers, payload = raw_request("/custom-error")
            self.assertEqual(status, 409)
            self.assertEqual(dict(headers)["content-type"], "application/json")
            self.assertEqual(dict(headers)["x-error"], "capacity")
            self.assertEqual(json.loads(payload), {"detail": 'No café "seat"\nleft'})
            for path in ("/invalid-code", "/invalid-header", "/tampered-error", "/final-100", "/final-101",
                         "/nonfinite-model", "/nonfinite-model?single=true"):
                with self.subTest(path=path):
                    status, _, payload = raw_request(path)
                    self.assertEqual(status, 500)
                    self.assertNotIn(b"must not escape", payload)
            self.assertEqual(request("GET", "/quoted-default"), special)
            schema = request("GET", "/openapi.json")
            self.assertNotIn("description", schema["info"])
            self.assertEqual(schema["paths"]["/created"]["get"]["summary"], 'A "quoted" café\nand a backslash \\')
            responses = schema["paths"]["/created"]["get"]["responses"]
            self.assertIn("200", responses)
            redirect = schema["paths"]["/redirect"]["get"]
            self.assertIn("@returns", redirect["description"])
            self.assertNotIn("```", redirect["responses"]["200"]["description"])
            self.assertEqual(redirect["responses"]["200"]["description"],
                "The empty redirect body; follow the Location header.")
            self.assertEqual(redirect["responses"]["200"]["content"]["text/plain"]["examples"]["default"]["value"], "")
            default = schema["paths"]["/quoted-default"]["get"]["parameters"][0]
            self.assertEqual(default["schema"]["default"], special)
            self.assertFalse(default["required"])
            self.assertNotIn("description", default)
            self.assertNotIn("description", schema["paths"]["/models"]["post"]["requestBody"])
            self.assertEqual(request("GET", "/method"), 7)
            defaults = request("POST", "/models", "{}")
            self.assertEqual(defaults, {"active": True, "ratio": 1.5, "small": 0.5, "nickname": None,
                "values": [], "count": 7, "children": [], "selected": None, "related": None})
            self.assertEqual(request("POST", "/models", "{}", content_type="text/plain"), defaults)
            model = {"active": False, "ratio": 2, "small": 1.5, "nickname": "Ada",
                "values": [-32768, 32767], "count": 255,
                "children": [{"name": "nested", "children": [{"name": "leaf", "children": []}]}],
                "selected": {"name": "selected", "children": []},
                "related": [{"name": special, "children": []}]}
            self.assertEqual(request("POST", "/models", json.dumps(model)), model)
            model["related"] = None
            self.assertEqual(request("POST", "/models", json.dumps(model)), model)
            model["related"] = []
            self.assertEqual(request("POST", "/models", json.dumps(model)), model)
            for invalid in ['{"active":1}', '{"nickname":1}', '{"values":["bad"]}', '{"values":[32768]}',
                    '{"children":[1]}', '{"children":{}}', '{"children":[{"extra":true}]}',
                    '{"related":{}}', '{"related":[1]}', '{"related":[{"extra":true}]}',
                    '{"count":256}', '{"count":-1}', '{"ratio":1e10000}', '{"small":1e40}', '{"internal":"leak"}', '{"selected":1}']:
                with self.subTest(invalid=invalid):
                    error = request("POST", "/models", invalid, status=422)
                    self.assertIn(error["detail"], {"Invalid request model", "Invalid JSON request body"})
            self.assertEqual(request("POST", "/form/echo", "name=Ada+Lovelace&scope=read&scope=write",
                content_type="application/x-www-form-urlencoded; charset=utf-8"),
                {"name": "Ada Lovelace", "scope": ["read", "write"]})
            self.assertEqual(request("POST", "/form/echo", '{"mode":"json"}'), {"mode": "json"})
            error = request("POST", "/form/echo", "name=%GG",
                status=422, content_type="application/x-www-form-urlencoded")
            self.assertEqual(error["detail"], "Invalid request body")
            request("POST", "/form/echo", "name=x", status=415,
                content_type="text/plain", response_type="text/plain; charset=utf-8")
            schema = request("GET", "/openapi.json")
            self.assertEqual(set(schema["paths"]["/form/echo"]["post"]["requestBody"]["content"]),
                {"application/json", "application/x-www-form-urlencoded"})
            self.assertIn("415", schema["paths"]["/form/echo"]["post"]["responses"])
            form_schema = schema["paths"]["/form/echo"]["post"]["requestBody"]["content"]["application/x-www-form-urlencoded"]["schema"]
            self.assertEqual(form_schema["type"], "object")
            variants = form_schema["additionalProperties"]["oneOf"]
            self.assertTrue(any(value.get("type") == "string" for value in variants))
            self.assertTrue(any(value.get("type") == "array" and value.get("items", {}).get("type") == "string" for value in variants))
            operations = schema["paths"]["/method"]
            self.assertEqual(set(operations), {method.lower() for method in expected} | {"head", "options"})
            for method, value in expected.items():
                expected_type = "boolean" if isinstance(value, bool) else "integer" if isinstance(value, int) else "string"
                self.assertEqual(operations[method.lower()]["responses"]["200"]["content"]["application/json"]["schema"]["type"], expected_type)
            self.assertNotIn("content", operations["head"]["responses"]["200"])
            self.assertNotIn("content", operations["options"]["responses"]["204"])
            self.assertNotIn("200", operations["options"]["responses"])
            self.assertNotIn("content", schema["paths"]["/head-scalar"]["head"]["responses"]["200"])
            unknown_head = schema["paths"]["/unknown-length"]["head"]["responses"]
            self.assertIn("200", unknown_head)
            self.assertIn("204", unknown_head)
            self.assertNotIn("content", unknown_head["200"])
            self.assertNotIn("content", unknown_head["204"])
            self.assertEqual(schema["paths"]["/xml/value"]["get"]["operationId"], "xmlValue")
            self.assertTrue(schema["paths"]["/optional"]["get"]["operationId"].endswith("_get"))
            model_schema = schema["paths"]["/models"]["post"]["requestBody"]
            status, headers, payload = raw_request("/xml/value")
            self.assertEqual((status, dict(headers)["content-type"]), (200, "application/xml"))
            self.assertEqual(ElementTree.fromstring(payload).text, "<café & units>")
            self.assertEqual(dict(headers)["vary"], "Accept")
            status, headers, payload = raw_request("/yaml/value")
            self.assertEqual((status, dict(headers)["content-type"], yaml.safe_load(payload)),
                (200, "application/yaml", "yaml-default"))
            self.assertEqual(raw_request("/xml/value", {"Accept": "application/json"})[0], 406)
            for path in ("/method", "/legacy/value"):
                for accept in ("text/plain", "text/html", "image/png", "application/json;q=0"):
                    with self.subTest(path=path, accept=accept):
                        status, headers, payload = raw_request(path, {"Accept": accept})
                        self.assertEqual((status, dict(headers)["content-type"], json.loads(payload)),
                            (200, "application/json", 7))
                        self.assertNotIn("vary", dict(headers))
                self.assertNotIn("406", schema["paths"][path]["get"]["responses"])
            for accept in ("application/json; charset=utf-8", 'application/json;charset="UTF-8"',
                           "application/json, text/\xe9"):
                status, headers, payload = raw_request("/json/value", {"Accept": accept})
                self.assertEqual((status, json.loads(payload)), (200, 7))
                self.assertEqual(dict(headers)["vary"], "Accept")
            for accept in ("text/plain", "", "application/json;q=0, text/\xe9, */*;q=1"):
                status, headers, _ = raw_request("/json/value", {"Accept": accept})
                self.assertEqual(status, 406)
                self.assertEqual(dict(headers)["vary"], "Accept")
            for path, expected_status in (("/xml/failure", 500), ("/xml/denied", 404),
                                          ("/xml/invalid-xml", 500)):
                for accept, status in (("application/xml", expected_status), ("image/png", 406)):
                    response_status, headers, _ = raw_request(path, {"Accept": accept})
                    self.assertEqual(response_status, status)
                    tokens = {token.strip().lower() for name, value in headers
                              if name.lower() == "vary" for token in value.split(",")}
                    self.assertIn("accept", tokens)
                    if path == "/xml/denied" and status == 404:
                        self.assertNotIn("origin", tokens)
            for body in ("{broken", '{"active":1}'):
                status, headers, _ = raw_request("/xml/model",
                    {"Accept": "application/xml", "Content-Type": "application/json"}, "POST", body)
                self.assertEqual(status, 422)
                self.assertEqual(dict(headers)["vary"], "Accept")
            xml_schema = schema["paths"]["/xml/value"]["get"]["responses"]["200"]["content"]
            self.assertEqual(set(xml_schema), {"application/xml", "application/yaml"})
            self.assertEqual(ElementTree.fromstring(xml_schema["application/xml"]["examples"]["default"]["value"]).text,
                "<café & units>")
            null_content = schema["paths"]["/xml/nothing"]["get"]["responses"]["200"]["content"]
            self.assertIsNone(null_content["application/yaml"]["examples"]["default"]["value"])
            self.assertEqual(ElementTree.fromstring(null_content["application/xml"]["examples"]["default"]["value"]).get(
                "{http://www.w3.org/2001/XMLSchema-instance}nil"), "true")
            model_schema = schema["components"]["schemas"][model_schema["content"]["application/json"]["schema"]["$ref"].split("/")[-1]]
            self.assertNotIn("internal", model_schema["properties"])
            self.assertNotIn("description", model_schema)
            self.assertNotIn("description", model_schema["properties"]["active"])
            for name in ("nickname", "selected"):
                nullable = model_schema["properties"][name]
                self.assertIsInstance(nullable.get("description"), str)
                self.assertNotEqual(nullable["description"].strip(), "")
                self.assertNotEqual(nullable["description"], "none")
                self.assertEqual(nullable["anyOf"][1], {"type": "null"})
            child_ref = model_schema["properties"]["children"]["items"]["$ref"]
            child_schema = schema["components"]["schemas"][child_ref.split("/")[-1]]
            self.assertEqual(child_schema["properties"]["children"]["items"]["$ref"], child_ref)
        finally:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
            process.stderr.close()

    def test_declared_response_schemas_and_optional_raw_query(self):
        directory = self.application_workspace("declared-response-schemas")
        declarations = ["api", "api::rows", "api::rows::quantity", "sample",
            "sample::quantities", "quantity-value", "detail", "api::typed",
            "api::typed-item", "item"]
        write_input(directory / "package.toml", "\n".join([
            'package = "http-annotation-test"',
            '[namespaces]',
            'http-annotation-test = "src"',
            '[terrane-dependencies.streaky.http-server]',
            f'path = "{os.path.relpath(PACKAGE, directory)}"',
            '[consumers.http]',
            'tool = "streaky/http-server::http"',
            'declarations = [' + ', '.join(json.dumps("/http-annotation-test::" + name)
                for name in declarations) + ']',
        ]))
        write_input(directory / "src/main.trn", r"""namespace http-annotation-test
from /core/collections import list, map
from /core/documents import document-value
from /core/documents/json import parse-json, default-json-options
from /core/errors import throwable
from /core/networking import listen-tcp
from /generated/http-server import mount-annotated
from /streaky/http-server import api as http-api, create-application, http-error
from /streaky/http-server/annotations import endpoint, query, response-model, response-schema, route-group

@[response-model;]
class quantity-value
    amount int

@[response-model;]
class sample
    @[doc; Sample quantities by label.]
    quantities map of string, quantity-value metadata (external-name = 'byLabel')
    nested map of string, map of string, int
    batches map of string, list of quantity-value
    matrix list of list of int

@[response-model;]
class detail
    detail string

class item
    amount int = 0

@[route-group;]
class api uses http-api
    @[endpoint; path = '/rows', tags = (list; 'example'), deprecated = true]
    @[response-schema; status = 200, schema = sample, shape = 'array', description = 'Sample rows']
    @[response-schema; status = 422, schema = detail, description = 'Invalid quantity']
    @[response-schema; status = 500, schema = string, content-type = 'text/plain']
    async function rows document-value throws throwable; @[query; schema-type = 'integer'] quantity string|none = none
        if quantity != none
            if quantity == ''
                response = this.response
                if response != none
                    response.set-status; 422
                return (parse-json; '{"detail":"Quantity is empty"}', (default-json-options;)).value
            if quantity != '+01'
                throw http-error; 500, 'unexpected quantity'
            return (parse-json; '[{"byLabel":{"a":{"amount":1}},"nested":{"a":{"b":2}},"batches":{"a":[{"amount":3}]},"matrix":[[4,5]]}]', (default-json-options;)).value
        return (parse-json; '[]', (default-json-options;)).value

    @[endpoint; path = '/typed']
    @[response-schema; status = 200, schema = int]
    @[response-schema; status = 404, schema = none]
    async function typed int;
        return 7

    @[endpoint; path = '/typed-item']
    @[response-schema; status = 200, schema = item]
    async function typed-item item;
        return instance item;

async function main throws throwable;
    app = mount-annotated; (create-application;)
    listener = await listen-tcp; '127.0.0.1:0'
    print; listener.local-address
    await app.serve-listener; move listener
main
""")
        built = run_compiler([str(COMPILER), "build", str(directory)],
            label="declared response schemas and raw queries", capture_output=True, text=True, timeout=COMPILER_TIMEOUT)
        self.assertEqual(built.returncode, 0, built.stderr)
        with subprocess.Popen([built.stdout.strip().splitlines()[-1]],
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE) as process:
            try:
                readable, _, _ = select.select([process.stdout], [], [], 10)
                self.assertTrue(readable, "Schema fixture did not report its bound address")
                address = process.stdout.readline().decode().strip()
                self.assertTrue(address, process.stderr.read().decode() if not address else "")
                host, port = address.rsplit(":", 1)

                def request(path):
                    connection = http.client.HTTPConnection(host, int(port), timeout=5)
                    try:
                        connection.request("GET", path)
                        with connection.getresponse() as response:
                            return response.status, response.headers["Content-Type"], response.read()
                    finally:
                        connection.close()

                self.assertEqual(request("/rows"), (200, "application/json", b"[]"))
                status, media, body = request("/rows?quantity=%2B01&quantity=ignored")
                self.assertEqual((status, media, json.loads(body)),
                    (200, "application/json", [{
                        "byLabel": {"a": {"amount": 1}},
                        "nested": {"a": {"b": 2}},
                        "batches": {"a": [{"amount": 3}]},
                        "matrix": [[4, 5]],
                    }]))
                status, media, body = request("/rows?quantity=")
                self.assertEqual((status, media, json.loads(body)),
                    (422, "application/json", {"detail": "Quantity is empty"}))
                self.assertEqual(request("/rows?quantity=null"),
                    (500, "text/plain; charset=utf-8", b"unexpected quantity"))
                status, media, body = request("/typed-item")
                self.assertEqual((status, media, json.loads(body)),
                    (200, "application/json", {"amount": 0}))

                status, _, body = request("/openapi.json")
                self.assertEqual(status, 200)
                schema = json.loads(body)
                schemas = schema["components"]["schemas"]

                def resolve(fragment):
                    return schemas[fragment["$ref"].split("/")[-1]]

                operation = schema["paths"]["/rows"]["get"]
                self.assertEqual(operation["tags"], ["example"])
                self.assertIs(operation["deprecated"], True)
                query = operation["parameters"][0]
                self.assertIs(query["required"], False)
                self.assertEqual(query["schema"], {"type": "integer"})
                successful = operation["responses"]["200"]
                self.assertEqual(successful["description"], "Sample rows")
                array = successful["content"]["application/json"]["schema"]
                self.assertEqual(array["type"], "array")
                sample = resolve(array["items"])
                self.assertCountEqual(sample["required"], ["byLabel", "nested", "batches", "matrix"])
                mapping = sample["properties"]["byLabel"]
                self.assertEqual(mapping["type"], "object")
                self.assertEqual(mapping["description"], "Sample quantities by label.")
                value_schema = resolve(mapping["additionalProperties"])
                self.assertEqual(value_schema["properties"]["amount"]["type"], "integer")
                fields = sample["properties"]
                self.assertEqual(fields["nested"], {
                    "type": "object",
                    "additionalProperties": {
                        "type": "object",
                        "additionalProperties": {"type": "integer"},
                    },
                })
                self.assertEqual(fields["batches"]["type"], "object")
                batch_values = fields["batches"]["additionalProperties"]
                self.assertEqual(batch_values["type"], "array")
                self.assertEqual(resolve(batch_values["items"]), value_schema)
                matrix = fields["matrix"]
                self.assertEqual(matrix["type"], "array")
                self.assertEqual(matrix["items"]["type"], "array")
                self.assertEqual(matrix["items"]["items"]["type"], "integer")
                invalid = operation["responses"]["422"]
                self.assertEqual(invalid["description"], "Invalid quantity")
                self.assertEqual(resolve(invalid["content"]["application/json"]["schema"])["required"], ["detail"])
                self.assertEqual(operation["responses"]["500"]["content"]["text/plain"]["schema"], {"type": "string"})
                typed = schema["paths"]["/typed"]["get"]["responses"]
                self.assertEqual(typed["200"]["content"]["application/json"]["schema"], {"type": "integer"})
                self.assertNotIn("content", typed["404"])
                typed_item = schema["paths"]["/typed-item"]["get"]["responses"]["200"]
                item = resolve(typed_item["content"]["application/json"]["schema"])
                self.assertEqual(item["title"], "item")
                self.assertEqual(item["properties"]["amount"], {"type": "integer"})
            finally:
                process.kill()

    def test_duplicate_documented_status_is_rejected(self):
        self.check("from /streaky/http-server/annotations import response-schema\n"
            "@[endpoint; path = '/value']\n"
            "@[response-schema; status = 422, schema = none]\n"
            "@[response-schema; status = 422, schema = string]\n"
            "async function value string;\n    return 'ok'\n", ["value"], origin="value",
            message="duplicate HTTP response schema status: 422")


if __name__ == "__main__":
    unittest.main()
