import ast
import asyncio
import importlib.util
import pathlib
import sys
import types
import pytest

PATCHED_DIR = pathlib.Path(__file__).resolve().parents[1]

# --- Load resolve_select_option_value directly from patched pls_search_harvest_core.py ---
def _load_core_fn(fn_name: str):
    src = (PATCHED_DIR / "scraper/pls_search_harvest_core.py").read_text()
    tree = ast.parse(src)
    ns = {"Dict": dict, "Any": object}
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == fn_name:
            mod = ast.Module(body=[node], type_ignores=[])
            exec(compile(mod, str(PATCHED_DIR / "scraper/pls_search_harvest_core.py"), "exec"), ns)
            return ns[fn_name]
    raise AssertionError(f"{fn_name} not found")

resolve_select_option_value = _load_core_fn("resolve_select_option_value")

PLS_REPORTER_FIELD = {
    "kind": "select",
    "name": "Citation_Category_Search_dropdown",
    "selector": "#Citation_Category_Search_dropdown",
    "options": [
        "CLC", "CLCN", "CLD", "GBLR", "MLD", "PLD", "PCRLJ", "PCRLJN",
        "PLC", "PLC N", "PLC(CS)", "PLC(CS)N", "PTD", "SCMR", "YLR", "YLRN",
    ],
    "option_labels": [
        ["CLC", "CLC"], ["CLCN", "CLCN"], ["CLD", "CLD"], ["GBLR", "GBLR"],
        ["MLD", "MLD"], ["PLD", "PLD"], ["PCRLJ", "PCRLJ"], ["PCRLJN", "PCRLJN"],
        ["PLC", "PLC"], ["PLC N", "PLCN"], ["PLC(CS)", "PLC(CS)"], ["PLC(CS)N", "PLC(CS)N"],
        ["PTD", "PTD"], ["SCMR", "SCMR"], ["YLR", "YLR"], ["YLRN", "YLRN"],
    ],
}


def test_resolve_select_option_exact():
    assert resolve_select_option_value(PLS_REPORTER_FIELD, "PLD") == "PLD"
    assert resolve_select_option_value(PLS_REPORTER_FIELD, "SCMR") == "SCMR"


def test_resolve_select_option_pcrlj_case_insensitive():
    # Bug 2: query_json uses 'PCrLJ' while live PLS dropdown option is 'PCRLJ'
    assert resolve_select_option_value(PLS_REPORTER_FIELD, "PCrLJ") == "PCRLJ"
    assert resolve_select_option_value(PLS_REPORTER_FIELD, "PCrLJN") == "PCRLJN"


def test_resolve_select_option_label_and_whitespace():
    assert resolve_select_option_value(PLS_REPORTER_FIELD, "PLCN") == "PLC N"
    assert resolve_select_option_value(PLS_REPORTER_FIELD, "plc n") == "PLC N"


def test_resolve_select_option_non_select_or_unknown():
    assert resolve_select_option_value({"kind": "text"}, "PCrLJ") == "PCrLJ"
    assert resolve_select_option_value(PLS_REPORTER_FIELD, "NONEXISTENT") == "NONEXISTENT"


# --- Load _resolve_select_option directly from patched session_manager.py ---
def _load_session_method(method_name: str):
    src = (PATCHED_DIR / "scraper/auth/session_manager.py").read_text()
    tree = ast.parse(src)
    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            if node.name != "PlaywrightBrowser":
                continue
            for item in node.body:
                if isinstance(item, ast.AsyncFunctionDef) and item.name == method_name:
                    ns = {}
                    mod = ast.Module(body=[item], type_ignores=[])
                    exec(compile(mod, str(PATCHED_DIR / "scraper/auth/session_manager.py"), "exec"), ns)
                    return ns[method_name]
    raise AssertionError(f"{method_name} not found")

_resolve_select_option = _load_session_method("_resolve_select_option")


class _FakePage:
    def __init__(self, opts):
        self._opts = opts

    async def evaluate(self, _script, _selector):
        return self._opts


class _FakeSession:
    def __init__(self, opts):
        self._page = _FakePage(opts)

    async def _wrap(self, coro):
        return await coro


def test_live_select_option_resolves_pcrlj():
    sess = _FakeSession(PLS_REPORTER_FIELD["option_labels"])
    resolved = asyncio.run(_resolve_select_option(sess, "#Citation_Category_Search_dropdown", "PCrLJ"))
    assert resolved == "PCRLJ"


def test_live_select_option_resolves_plcn_label():
    sess = _FakeSession(PLS_REPORTER_FIELD["option_labels"])
    resolved = asyncio.run(_resolve_select_option(sess, "#Citation_Category_Search_dropdown", "PLCN"))
    assert resolved == "PLC N"


def test_live_select_option_fails_fast_on_missing():
    sess = _FakeSession(PLS_REPORTER_FIELD["option_labels"])
    with pytest.raises(ValueError, match="not found in live options"):
        asyncio.run(_resolve_select_option(sess, "#Citation_Category_Search_dropdown", "UNKNOWN_REP"))


# --- Verify Bug 1: _terminal_gap_clause & _hot_positive_gap_clause SQL logic ---
class _FakeCol:
    def __init__(self, name):
        self.name = name

    def ilike(self, pat):
        return ("ilike", self.name, pat)

    def is_(self, val):
        return ("is", self.name, val)

    def in_(self, vals):
        return ("in", self.name, tuple(vals))


class _FakeModel:
    last_error = _FakeCol("last_error")
    status = _FakeCol("status")


class _Expr:
    def __init__(self, op, *args):
        self.op = op
        self.args = args

    def __invert__(self):
        return _Expr("not", self)

    def __gt__(self, other):
        return _Expr("gt", self, other)

    def eval(self, row: dict) -> bool:
        if self.op == "and":
            return all(self._ev(a, row) for a in self.args)
        if self.op == "or":
            return any(self._ev(a, row) for a in self.args)
        if self.op == "not":
            return not self._ev(self.args[0], row)
        if self.op == "gt":
            return self._ev(self.args[0], row) > self.args[1]
        if self.op == "const":
            return self.args[0]
        if self.op == "gap":
            return row["gap_size"]
        raise ValueError(self.op)

    @staticmethod
    def _ev(x, row):
        if isinstance(x, _Expr):
            return x.eval(row)
        if isinstance(x, tuple):
            kind = x[0]
            if kind == "ilike":
                v = row.get(x[1])
                if v is None:
                    return False
                prefix = x[2].rstrip("%").lower()
                return str(v).lower().startswith(prefix)
            if kind == "is":
                return row.get(x[1]) is x[2]
            if kind == "in":
                return row.get(x[1]) in x[2]
        return bool(x)


def _load_hot_clause_fns():
    src = (PATCHED_DIR / "scraper/tasks/pls_search_harvest.py").read_text()
    tree = ast.parse(src)
    ns = {
        "PlsSearchHarvestQuery": _FakeModel,
        "UNRESOLVED_LINKED_GAP_PREFIX": "unresolved linked gap",
        "UNRESOLVED_SITE_TOTAL_GAP_PREFIX": "unresolved site total gap",
        "and_": lambda *a: _Expr("and", *a),
        "or_": lambda *a: _Expr("or", *a),
        "_remaining_gap_sql": lambda: _Expr("gap"),
        "_citation_only_clause": lambda: _Expr("const", False),
        "_pre_frontier_year_clause": lambda: _Expr("const", False),
        "_retry_ready_clause": lambda: _Expr("const", True),
        "_has_harvest_children": lambda _m: _Expr("const", False),
    }
    wanted = {"_terminal_gap_clause", "_hot_positive_gap_clause"}
    nodes = [n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in wanted]
    assert len(nodes) == 2
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(PATCHED_DIR / "scraper/tasks/pls_search_harvest.py"), "exec"), ns)
    return ns["_terminal_gap_clause"], ns["_hot_positive_gap_clause"]


def test_hot_positive_gap_excludes_plc_2017_unresolved_linked_gap():
    _term, _hot = _load_hot_clause_fns()
    expr = _hot()
    plc_2017 = {
        "gap_size": 40,
        "status": "done",
        "last_error": "unresolved linked gap: 40 row(s) still unmatched after detail fetch",
    }
    assert expr.eval(plc_2017) is False


def test_hot_positive_gap_excludes_unresolved_site_total_gap():
    _term, _hot = _load_hot_clause_fns()
    expr = _hot()
    row = {
        "gap_size": 12,
        "status": "done",
        "last_error": "unresolved site total gap: site total exceeds enumerated rows by 12",
    }
    assert expr.eval(row) is False


def test_hot_positive_gap_keeps_active_progressing_gap():
    _term, _hot = _load_hot_clause_fns()
    expr = _hot()
    scmr_2025 = {"gap_size": 25, "status": "done", "last_error": None}
    retrying = {"gap_size": 10, "status": "in_progress", "last_error": "linked rows still unmatched (10); will retry detail fetch"}
    assert expr.eval(scmr_2025) is True
    assert expr.eval(retrying) is True


class StopProbe(Exception):
    pass


def test_playwright_browser_submit_search_uses_resolved_select_option(monkeypatch):
    import scraper.search_form_roles as roles
    from scraper.auth import session_manager as sm

    class Page(_FakePage):
        def __init__(self, opts):
            super().__init__(opts)
            self.selected = []

        async def select_option(self, selector, value):
            self.selected.append((selector, value))

    fields = {
        "reporter": {
            "selector": "#Citation_Category_Search_dropdown",
            "kind": "select",
        },
        "submit": {"selector": "#submit"},
    }
    monkeypatch.setattr(sm, "search_map_uses_dashboard_citation_panel", lambda _: False)
    monkeypatch.setattr(roles, "resolve_harvest_fields", lambda _: fields)

    page = Page(PLS_REPORTER_FIELD["option_labels"])
    async def click(selector):
        pass
    page.click = click

    browser = sm.PlaywrightBrowser.__new__(sm.PlaywrightBrowser)
    browser._page = page
    async def immediate(fn):
        await fn()
        raise StopProbe()
    browser._wait_for_post_submit_navigation = immediate

    with pytest.raises(StopProbe):
        asyncio.run(browser.submit_search({}, {"reporter": "PCrLJ"}))
    assert page.selected == [("#Citation_Category_Search_dropdown", "PCRLJ")]


