import ast
import os
import re

from odoo.tests import BaseCase, tagged

MODULE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _source_files(*extensions):
    for directory, dirs, files in os.walk(MODULE_DIR):
        dirs[:] = [d for d in dirs if d not in ("tests", "__pycache__")]
        for name in files:
            if name.endswith(extensions):
                yield os.path.join(directory, name)


def _read(path):
    with open(path, encoding="utf8") as source:
        return source.read()


def _python_trees():
    return {path: ast.parse(_read(path)) for path in _source_files(".py")}


@tagged("post_install", "-at_install")
class TestSourceHygiene(BaseCase):
    """Rules about how the module is written that are cheap to keep and costly to lose."""

    def test_models_do_not_use_the_http_request_layer(self):
        offenders = []
        for path, tree in _python_trees().items():
            if f"{os.sep}models{os.sep}" not in path:
                continue
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom) and (node.module or "").startswith("odoo.http"):
                    offenders.append(path)
        self.assertFalse(offenders, "model code must receive what it needs as arguments instead of reading the request")

    def test_frontend_does_not_write_text_into_the_page_with_innerhtml(self):
        self.assertFalse([p for p in _source_files(".js") if "innerHTML" in _read(p)])

    def test_frontend_loads_scripts_only_from_fortis_hosts_through_odoos_loader(self):
        hosts, uses_loader = set(), False
        for path in _source_files(".js"):
            source = _read(path)
            uses_loader |= "loadJS" in source
            hosts |= set(re.findall(r"https?://([^/\s\"'`]+)", source))
        self.assertTrue(uses_loader)
        self.assertLessEqual(hosts, {"js.fortis.tech", "js.sandbox.fortis.tech"})

    def test_frontend_sends_both_the_transaction_id_and_the_token_id_to_confirm(self):
        source = " ".join(_read(p) for p in _source_files(".js"))
        for expected in ("/payment/fortis/confirm", "fortis_transaction_id", "fortis_token_id"):
            self.assertIn(expected, source)

    def test_frontend_tears_down_the_previous_form_before_preparing_a_new_one(self):
        source = " ".join(_read(p) for p in _source_files(".js"))
        self.assertRegex(source, r"_prepareInlineForm[\s\S]{0,400}_fortisTeardown\(\)")

    def test_source_does_not_use_the_legacy_zeamster_v2_api(self):
        offenders = [p for p in _source_files(".py", ".js", ".xml", ".csv", ".scss") if re.search(r"zeamster|/v2/", _read(p), re.I)]
        self.assertFalse(offenders)

    def test_source_has_no_broad_exception_handlers(self):
        offenders = [
            f"{os.path.relpath(path, MODULE_DIR)}:{node.lineno}"
            for path, tree in _python_trees().items() for node in ast.walk(tree)
            if isinstance(node, ast.ExceptHandler)
            and (node.type is None or (isinstance(node.type, ast.Name) and node.type.id in ("Exception", "BaseException")))
        ]
        self.assertFalse(offenders, "catch the specific exceptions that can happen")

    def test_source_has_no_imports_inside_functions(self):
        offenders = [
            f"{os.path.relpath(path, MODULE_DIR)}:{node.lineno}"
            for path, tree in _python_trees().items() for function in ast.walk(tree)
            if isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef))
            for node in ast.walk(function) if isinstance(node, (ast.Import, ast.ImportFrom))
        ]
        self.assertFalse(offenders)

    def test_source_does_not_disable_tracking(self):
        self.assertFalse([p for p in _source_files(".py") if "tracking_disable" in _read(p)])

    def test_provider_does_not_write_data_in_register_hook(self):
        offenders = [
            path for path, tree in _python_trees().items() for node in ast.walk(tree)
            if isinstance(node, ast.FunctionDef) and node.name == "_register_hook"
        ]
        self.assertFalse(offenders, "data belongs in data files or migrations, not in code run on every registry load")

    def test_manifest_depends_on_the_modules_the_code_uses(self):
        manifest = ast.literal_eval(_read(os.path.join(MODULE_DIR, "__manifest__.py")))
        self.assertLessEqual({"sale", "website_sale", "account_payment"}, set(manifest["depends"]))

    def test_manifest_does_not_declare_the_provider_as_an_application(self):
        """A payment provider extends Accounting and eCommerce; it is not a standalone application."""
        manifest = ast.literal_eval(_read(os.path.join(MODULE_DIR, "__manifest__.py")))
        self.assertIsNot(manifest.get("application"), True, "__manifest__.py sets 'application': True")
