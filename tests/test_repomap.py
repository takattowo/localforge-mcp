"""The repo map: a ranked, token-budgeted outline of a repo's files and their definitions."""
import os
import re
import shutil
import subprocess
import textwrap
import time
import warnings

import pytest
from agent_runtime.repomap import _damped, _parse, build_map


def write(root, files):
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(text), encoding="utf-8")


def paths(res):
    return [f["path"] for f in res["files"]]


def lines(res):
    """Map lines without their source line numbers (`12│def f():` -> `│def f():`)."""
    return [re.sub(r"^\d+│", "│", line) for line in res["text"].splitlines()]


def cost(text):
    # what the budget counts: a non-ASCII character is 2
    return len(text) + sum(ord(c) > 127 for c in text)


MIXED = {
    "core/engine.py": """
        class Engine:
            def start(self): pass
        def run_engine(): pass
        def tick(): pass
    """,
    "app/a.py": """
        from core.engine import Engine, run_engine
        def main_a():
            Engine(); run_engine()
    """,
    "app/b.py": """
        from core.engine import Engine
        def main_b():
            Engine().start()
    """,
    "app/c.py": """
        from core import engine
        def main_c():
            engine.tick()
    """,
    "web/api.ts": """
        export class ApiClient {}
        export function fetchData() {}
    """,
    "web/page.ts": """
        import { ApiClient } from './api';
        export function render() { new ApiClient(); fetchData(); }
    """,
    "web/other.ts": """
        export function other() { return new ApiClient(); }
    """,
    "svc/Core.cs": """
        public class CoreService
        {
            public void Execute() { }
        }
    """,
    "svc/Use.cs": """
        public class Use
        {
            public void Go() { var s = new CoreService(); s.Execute(); }
        }
    """,
}


# --- ranking and focus ---------------------------------------------------

def test_central_module_ranks_first(tmp_path):
    write(tmp_path, MIXED)
    res = build_map(tmp_path)
    assert paths(res)[0] == "core/engine.py"
    scores = [f["score"] for f in res["files"]]
    assert scores == sorted(scores, reverse=True)
    assert res["files_total"] == res["files_scanned"] == len(MIXED)
    assert not res["truncated"]


def test_python_import_alone_links_files(tmp_path):
    # No name is used, only `import zeta`: ties would put alpha.py first.
    write(tmp_path, {
        "alpha.py": "def lonely(): pass\n",
        "zeta.py": "def target(): pass\n",
        "u1.py": "import zeta\ndef one(): pass\n",
        "u2.py": "import zeta\ndef two(): pass\n",
    })
    assert paths(build_map(tmp_path))[0] == "zeta.py"


def test_specific_names_outweigh_generic_ones(tmp_path):
    # `count` is used by more files, but `compute_totals` is the real link.
    write(tmp_path, {
        "a_common.py": "def count(x): pass\n",
        "z_special.py": "def compute_totals(x): pass\n",
        "u1.py": "def one(): return count(1) + compute_totals(1)\n",
        "u2.py": "def two(): return count(2) + compute_totals(2)\n",
        "u3.py": "def three(): return count(3)\n",
    })
    assert paths(build_map(tmp_path))[0] == "z_special.py"


def test_test_files_rank_below_equally_used_source(tmp_path):
    write(tmp_path, {
        "tests/helpers.py": "def build_fixture(): pass\n",
        "zlib/core.py": "def build_service(): pass\n",
        "app/u1.py": "def one(): return build_fixture() + build_service()\n",
        "app/u2.py": "def two(): return build_fixture() + build_service()\n",
    })
    assert paths(build_map(tmp_path))[0] == "zlib/core.py"


def users_of(names, n=5):
    return {f"src/u{i}.js": f"export function user{i}() {{ {'; '.join(x + '()' for x in names)}; }}\n" for i in range(n)}


def test_a_test_mock_used_everywhere_ranks_below_real_source(tmp_path):
    # Every user calls three mock names and one real helper: without damping the mock wins.
    files = users_of(["classList", "appendChild", "querySelectorAll", "formatValue"])
    files["tests/dom_mock.js"] = "export function classList() {}\nexport function appendChild() {}\nexport function querySelectorAll() {}\n"
    files["src/util.js"] = "export function formatValue() {}\n"
    write(tmp_path, files)
    order = paths(build_map(tmp_path, budget_tokens=5000))
    assert order.index("src/util.js") < order.index("tests/dom_mock.js")


def test_a_generated_file_ranks_below_the_hand_written_one_next_to_it(tmp_path):
    files = users_of(["sendRequest", "parseResponse", "buildHeaders", "realService"])
    files["src/Api.g.cs"] = ("public partial class Api\n{\n    public void sendRequest() { }\n"
                             "    public void parseResponse() { }\n    public void buildHeaders() { }\n}\n")
    files["src/Real.cs"] = "public class Real\n{\n    public void realService() { }\n}\n"
    write(tmp_path, files)
    order = paths(build_map(tmp_path, budget_tokens=5000))
    assert order.index("src/Real.cs") < order.index("src/Api.g.cs")


@pytest.mark.parametrize("rel", [
    "tests/a.py", "Test/a.cs", "src/Tests/a.cs", "src/MyApp.Tests/Foo.cs", "x/MyApp.test/Foo.cs",
    "x/App.UnitTests/A.cs", "x/App.IntegrationTests/A.cs", "src/__mocks__/fs.js", "Cypress/e2e/a.js",
    "pkg/testdata/x.go", "conftest.py", "sub/conftest.py", "src/TestHelpers.cs", "src/my_testutils.ts",
    "test_x.py", "TEST_X.PY", "x.test.ts", "FooTests.cs", "x.spec.ts",
    "Form1.Designer.cs", "Api.g.cs", "View.g.i.cs", "schema.generated.ts", "Migrations/2020_Init.cs",
    "db/migrations/x.py", "api_pb2.py", "api_pb2_grpc.py", "api.pb.go", "types.d.ts"])
def test_test_and_generated_paths_are_damped(rel):
    assert _damped(rel)


@pytest.mark.parametrize("rel", ["src/contest.py", "src/latest.py", "src/Attestation.cs", "src/testing.py",
                                 "src/Program.cs", "src/designer.ts", "src/migrate.py", "src/protest.go"])
def test_ordinary_paths_are_not_damped(rel):
    assert not _damped(rel)


def test_a_name_too_generic_to_link_is_not_a_files_top_symbol(tmp_path):
    # send_async is defined in 6 files, so it makes no edges and must not win d0's first slot.
    files = {f"d{i}.py": "def send_async(): pass\n" for i in range(6)}
    files["d0.py"] += "def process_order(): pass\n"
    files.update({f"u{i}.py": "def use(): send_async()\n" for i in range(10)})
    files["u0.py"] += "def other(): process_order()\n"
    write(tmp_path, files)
    res = build_map(tmp_path, budget_tokens=10)
    assert lines(res) == ["d0.py:", "⋮", "│def process_order():"]


@pytest.mark.parametrize("entry,sibling", [
    ("src/Program.cs", "src/Alpha.cs"), ("web/index.ts", "web/aaa.ts"), ("main.py", "aaa.py"),
    ("svc/__main__.py", "svc/AAA.py"), ("cli/CLI.py", "cli/Aaa.py")])
def test_an_entry_point_ranks_above_a_sibling_of_the_same_shape(tmp_path, entry, sibling):
    src = {".cs": "public class {0}\n{{\n    public void Run{0}() {{ }}\n}}\n", ".ts": "export function run{0}() {{}}\n",
           ".py": "def run_{0}(): pass\n"}[os.path.splitext(entry)[1]]
    write(tmp_path, {entry: src.format("E"), sibling: src.format("S")})
    assert paths(build_map(tmp_path))[0] == entry


def test_a_deep_index_file_is_not_an_entry_point(tmp_path):
    write(tmp_path, {"a/b/index.ts": "export function runE() {}\n", "a/b/aaa.ts": "export function runS() {}\n"})
    assert paths(build_map(tmp_path))[0] == "a/b/aaa.ts"


@pytest.mark.parametrize("definers,top", [(5, "d0.py"), (6, "z.py")])
def test_a_name_defined_in_more_than_five_files_makes_no_edges(tmp_path, definers, top):
    files = {f"d{i}.py": "def shared_helper(): pass\n" for i in range(definers)}
    files.update({f"u{i}.py": f"def use_{i}(): shared_helper()\n" for i in range(4)})
    files["u0.py"] += "def more(): unique_target()\n"
    files["z.py"] = "def unique_target(): pass\n"
    write(tmp_path, files)
    assert paths(build_map(tmp_path))[0] == top


def test_a_leading_underscore_name_weighs_less(tmp_path):
    write(tmp_path, {
        "a_private.py": "def _build_report(): pass\n", "z_public.py": "def build_summary(): pass\n",
        "u1.py": "def one(): _build_report(); build_summary()\n", "u2.py": "def two(): _build_report(); build_summary()\n"})
    assert paths(build_map(tmp_path))[0] == "z_public.py"


def test_a_package_init_is_linked_by_its_folder_name(tmp_path):
    write(tmp_path, {"pkg/__init__.py": "def setup(): pass\n", "aaa.py": "def lonely(): pass\n",
                     "u1.py": "import pkg\ndef one(): pass\n", "u2.py": "import pkg\ndef two(): pass\n"})
    assert paths(build_map(tmp_path))[0] == "pkg/__init__.py"


def test_two_builds_give_the_same_map(tmp_path):
    write(tmp_path, MIXED)
    one, two = build_map(tmp_path, budget_tokens=300), build_map(tmp_path, budget_tokens=300)
    assert one["text"] == two["text"] and one["files"] == two["files"]


@pytest.mark.parametrize("root", ["missing", "file.py"])
def test_a_missing_or_non_folder_root_gives_an_empty_map(tmp_path, root):
    write(tmp_path, {"file.py": "def f(): pass\n"})
    res = build_map(tmp_path / root)
    assert res["text"] == "" and res["files_total"] == 0
    assert res["notes"] == ["not a folder: " + str(tmp_path / root)]


def test_focus_on_a_path_pulls_that_file_up(tmp_path):
    write(tmp_path, MIXED)
    assert paths(build_map(tmp_path))[0] == "core/engine.py"
    assert paths(build_map(tmp_path, focus=["svc/Core.cs"]))[0] == "svc/Core.cs"
    absolute = str(tmp_path / "web" / "api.ts")
    assert paths(build_map(tmp_path, focus=[absolute]))[0] == "web/api.ts"


def test_focus_on_an_identifier_pulls_its_definer_up(tmp_path):
    write(tmp_path, MIXED)
    assert paths(build_map(tmp_path, focus=["ApiClient"]))[0] == "web/api.ts"


def test_unknown_focus_is_noted(tmp_path):
    write(tmp_path, MIXED)
    res = build_map(tmp_path, focus=["nothing_like_this"])
    assert any("nothing_like_this" in n and "focus" in n for n in res["notes"])
    assert paths(res)[0] == "core/engine.py"


# --- budget --------------------------------------------------------------

def big_repo(root):
    files = {"core/engine.py": "def run_engine(): pass\nclass Engine:\n    def go(self): pass\n"}
    for i in range(39):
        files[f"mod/m{i:02d}.py"] = (
            f"from core.engine import run_engine\n"
            f"def helper_{i}(a, b=1):\n    return run_engine()\n"
            f"class Thing{i}:\n    def method_{i}(self, x): pass\n    def other_{i}(self): pass\n")
    write(root, files)


def test_text_fits_the_budget_and_grows_with_it(tmp_path):
    big_repo(tmp_path)
    sizes = []
    for budget in (60, 400, 5000):
        res = build_map(tmp_path, budget_tokens=budget)
        assert len(res["text"]) <= budget * 4
        assert res["files"][0]["path"] == "core/engine.py"
        sizes.append(len(res["files"]))
    assert sizes[0] < sizes[1] <= sizes[2]
    assert build_map(tmp_path, budget_tokens=60)["truncated"]
    full = build_map(tmp_path, budget_tokens=5000)
    assert not full["truncated"] and len(full["files"]) == 40


def test_a_budget_too_small_for_anything_gives_empty_text(tmp_path):
    big_repo(tmp_path)
    res = build_map(tmp_path, budget_tokens=1)
    assert res["text"] == "" and res["files"] == [] and res["truncated"]


def test_render_shape_has_path_header_bars_and_gaps(tmp_path):
    write(tmp_path, {"m.py": "def a(): pass\ndef b(): pass\ndef c(): pass\n"})
    full = lines(build_map(tmp_path))
    assert full == ["m.py:", "│def a():", "│def b():", "│def c():"]
    # A tight budget drops symbols and marks the gap.
    tight = lines(build_map(tmp_path, budget_tokens=8))
    assert tight[0] == "m.py:" and "⋮" in tight


def test_each_definition_shows_its_source_line(tmp_path):
    write(tmp_path, {
        "m.py": "import os\n\ndef a():\n    pass\nclass B:\n\n    def c(self): pass\n",
        "w.ts": "// x\n\nexport class W {\n  run(): void {\n  }\n}\nexport function go() {}\n",
    })
    text = build_map(tmp_path, budget_tokens=5000)["text"].splitlines()
    assert text[text.index("m.py:") + 1:text.index("m.py:") + 4] == ["3│def a():", "5│class B:", "7│    def c(self):"]
    assert text[text.index("w.ts:") + 1:text.index("w.ts:") + 4] == [
        "3│export class W {", "4│    run(): void {", "7│export function go() {}"]


def test_a_footer_says_what_was_left_out(tmp_path):
    big_repo(tmp_path)
    cut = build_map(tmp_path, budget_tokens=1000)["text"].splitlines()
    assert re.fullmatch(r"… \+\d+ files and \d+ symbols not shown \(budget\)", cut[-1])
    assert sum(line.startswith("… ") for line in cut) == 1
    full = build_map(tmp_path, budget_tokens=20000)
    assert not full["truncated"] and not any(line.startswith("… ") for line in full["text"].splitlines())
    capped = build_map(tmp_path, budget_tokens=20000, max_files=5)["text"].splitlines()
    assert re.fullmatch(r"… \+35 files and 0 symbols not shown \(file cap\)", capped[-1])


@pytest.mark.parametrize("budget", [60, 1000, 4000])
def test_the_map_fits_the_budget_counting_non_ascii_as_two(tmp_path, budget):
    big_repo(tmp_path)
    assert cost(build_map(tmp_path, budget_tokens=budget)["text"]) <= budget * 4


# --- file list -----------------------------------------------------------

def test_built_in_excludes_and_non_source_files_are_skipped(tmp_path):
    skipped = [".git/hooks/h.py", "node_modules/pkg/index.js", ".venv/lib/x.py", "venv/g.py",
               "__pycache__/m.py", "dist/a.js", "build/out.js", "target/x.rs", "bin/Debug/x.cs",
               "obj/x.cs", ".next/b.js", ".idea/f.py", ".vs/d.cs", ".godot/c.gd", ".tox/t.py",
               "sub/Bin/Release/y.cs", "sub/Obj/y.cs", "sub/Build/y.js", "sub/Node_Modules/p/y.js"]
    files = {p: "def f(): pass\n" for p in skipped}
    files.update({"src/ok.py": "def ok(): pass\n", "packages/ui/x.ts": "export function x() {}\n",
                  "docs/readme.md": "# hi\n", "data.json": "{}\n"})
    write(tmp_path, files)
    res = build_map(tmp_path)
    assert sorted(paths(res)) == ["packages/ui/x.ts", "src/ok.py"] and res["files_total"] == 2


def test_always_skipped_folders_apply_to_a_files_list(tmp_path):
    write(tmp_path, {"src/ok.py": "def ok(): pass\n", "VENV/lib/x.py": "def x(): pass\n",
                     "pkg/node_modules/y.js": "export function y() {}\n", "dist/z.py": "def z(): pass\n",
                     ".venv311/Lib/site-packages/w.py": "def w(): pass\n"})
    res = build_map(tmp_path, files=["src/ok.py", "VENV/lib/x.py", "pkg/node_modules/y.js", "dist/z.py",
                                     ".venv311/Lib/site-packages/w.py"])
    # dist/ is only skipped by the walk: a caller that lists it wants it
    assert sorted(paths(res)) == ["dist/z.py", "src/ok.py"]


def test_files_argument_replaces_discovery(tmp_path):
    write(tmp_path, {"a.py": "def a(): pass\n", "b.py": "def b(): pass\n", "notes.txt": "x\n"})
    res = build_map(tmp_path, files=["a.py", str(tmp_path / "notes.txt")])
    assert paths(res) == ["a.py"] and res["files_total"] == 1


@pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
def test_git_repo_uses_ls_files(tmp_path):
    write(tmp_path, {"tracked.py": "def t(): pass\n", "untracked.py": "def u(): pass\n",
                     "ignored.py": "def i(): pass\n", ".gitignore": "ignored.py\n"})
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "add", "--", "tracked.py"], cwd=tmp_path, check=True)
    res = build_map(tmp_path)
    assert sorted(paths(res)) == ["tracked.py", "untracked.py"]


@pytest.mark.skipif(shutil.which("git") is None, reason="git not installed")
def test_git_repo_without_gitignore_leaves_out_a_venv(tmp_path):
    write(tmp_path, {"app.py": "def app(): pass\n", "venv/lib/site.py": "def site(): pass\n",
                     ".venv/lib/x.py": "def x(): pass\n"})
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    res = build_map(tmp_path)
    assert paths(res) == ["app.py"] and res["files_total"] == 1


def test_vendored_and_minified_files_are_left_out_and_counted(tmp_path):
    long_line = "var a=" + "1+" * 3000 + "1;"
    write(tmp_path, {
        "src/app.js": "export function app() {}\n",
        "src/lib.min.js": "function m(){}\n", "src/main.bundle.js": "function b(){}\n",
        "src/1.chunk.js": "function c(){}\n", "vendor/v.py": "def v(): pass\n",
        "src/third_party/t.go": "func T() {}\n", "web/bower_components/b.js": "function bc(){}\n",
        "Site/wwwroot/lib/jq.js": "function jq(){}\n", "src/packed.js": (long_line + "\n") * 3,
    })
    res = build_map(tmp_path)
    assert paths(res) == ["src/app.js"]
    assert "8 vendored or minified files left out" in res["notes"]
    assert res["files_scanned"] == res["files_total"]


TWO = {"src/a.py": "def alpha(): pass\n", "src/b.py": "def beta(): pass\n", "lib/c.py": "def gamma(): pass\n"}


def test_a_single_string_focus_or_files_is_one_path(tmp_path):
    write(tmp_path, TWO)
    assert paths(build_map(tmp_path, focus="src/b.py"))[0] == "src/b.py"
    assert not build_map(tmp_path, focus="src/b.py")["notes"]
    assert paths(build_map(tmp_path, files="src/a.py")) == ["src/a.py"]
    assert paths(build_map(tmp_path, files=tmp_path / "src" / "a.py")) == ["src/a.py"]


@pytest.mark.skipif(os.name != "nt", reason="case-insensitive paths are a Windows thing")
def test_focus_ignores_case_on_windows(tmp_path):
    write(tmp_path, TWO)
    res = build_map(tmp_path, focus=["SRC/B.PY"])
    assert paths(res)[0] == "src/b.py" and not res["notes"]


@pytest.mark.skipif(os.name != "nt", reason="case-insensitive paths are a Windows thing")
def test_cache_is_shared_across_root_spellings(tmp_path):
    write(tmp_path, TWO)
    cache = {}
    assert build_map(str(tmp_path).upper(), cache=cache)["files_parsed"] == 3
    assert build_map(str(tmp_path).lower(), cache=cache)["files_parsed"] == 0


def test_files_order_does_not_change_the_map(tmp_path):
    write(tmp_path, TWO)
    one = build_map(tmp_path, files=["src/a.py", "src/b.py", "lib/c.py"])
    two = build_map(tmp_path, files=["lib/c.py", "src/b.py", "src/a.py"])
    assert one["text"] == two["text"] and paths(one) == paths(two)


def test_links_and_folders_are_skipped_and_counted(tmp_path):
    write(tmp_path, {"real.py": "def real_one(): pass\n"})
    (tmp_path / "folder.py").mkdir()
    res = build_map(tmp_path, files=["real.py", "folder.py"])
    assert paths(res) == ["real.py"]
    assert any("1 links or special files" in n for n in res["notes"])
    try:
        os.symlink(tmp_path / "real.py", tmp_path / "link.py")
    except (OSError, NotImplementedError):
        pytest.skip("this OS won't create a symlink here")
    res = build_map(tmp_path, files=["real.py", "link.py"])
    assert paths(res) == ["real.py"]
    assert any("1 links or special files" in n for n in res["notes"])


# --- extraction ----------------------------------------------------------

def test_python_signatures_elide_defaults_keep_return_annotation(tmp_path):
    write(tmp_path, {"m.py": """
        class Server(Base):
            def call(self, name, arguments, images=False):
                def inner(): pass
        async def fetch(a, /, b=1, *args, c=2, **kw) -> int:
            pass
        def plain(x, *, y): ...
        def typed(x: int, y: str = "s") -> list[int]: ...
    """})
    out = lines(build_map(tmp_path))
    assert "│class Server(Base):" in out
    assert "│    def call(self, name, arguments, images=…):" in out
    assert "│async def fetch(a, /, b=…, *args, c=…, **kw) -> int:" in out
    assert "│def plain(x, *, y):" in out
    assert "│def typed(x, y=…) -> list[int]:" in out
    assert not any("inner" in line for line in out)


def test_python_defs_guarded_by_if_try_and_with_count(tmp_path):
    write(tmp_path, {"g.py": """
        if X:
            def in_if(): pass
        else:
            def in_else(): pass
        try:
            def in_try(): pass
        except E:
            def in_except(): pass
        with lock:
            def in_with(): pass
        try:
            pass
        except* E:
            def in_except_star(): pass
    """})
    out = lines(build_map(tmp_path, budget_tokens=5000))
    for name in ("in_if", "in_else", "in_try", "in_except", "in_with", "in_except_star"):
        assert f"│def {name}():" in out


def test_python_class_keywords_and_long_signatures(tmp_path):
    args = ", ".join(f"argument_{i}" for i in range(30))
    write(tmp_path, {"k.py": f"class A(Base, metaclass=Meta, **extra):\n    pass\ndef long_one({args}): pass\n"})
    out = lines(build_map(tmp_path, budget_tokens=5000))
    assert "│class A(Base, metaclass=Meta, **extra):" in out
    sig = next(line for line in out if "long_one" in line)
    assert len(sig) == 1 + 120 and sig.endswith("…")


def test_crlf_files_give_defs_and_line_numbers(tmp_path):
    (tmp_path / "c.py").write_bytes(b"import os\r\n\r\ndef crlf_py():\r\n    pass\r\n")
    (tmp_path / "c.ts").write_bytes(b"// x\r\n\r\nexport function crlfTs() {\r\n}\r\n")
    text = build_map(tmp_path)["text"].splitlines()
    assert "3│def crlf_py():" in text and "3│export function crlfTs() {" in text


@pytest.mark.parametrize("indent,shown", [(8, True), (12, False)])
def test_a_member_too_far_inside_its_container_is_dropped(tmp_path, indent, shown):
    pad = " " * indent
    write(tmp_path, {"n.ts": f"export class A {{\n{pad}run(): void {{\n{pad}}}\n}}\n"})
    assert any("run(): void {" in line for line in lines(build_map(tmp_path))) is shown


def test_python_that_ast_cannot_read_falls_back_to_patterns(tmp_path):
    write(tmp_path, {"old.py": """
        print "hello"
        def old(x):
            print x
        class Legacy:
            def method(self): pass
    """, "good.py": "def fine(): pass\n"})
    res = build_map(tmp_path)
    out = lines(res)
    assert "│def old(x):" in out and "│class Legacy:" in out and "│    def method(self): pass" in out
    assert any(n.startswith("1 Python files read by patterns (syntax error)") and "old.py" in n for n in res["notes"])
    assert not any("skipped" in n for n in res["notes"])


def test_python_parse_warnings_stay_quiet(tmp_path, capsys):
    write(tmp_path, {"w.py": 'PATTERN = "\\d+"\ndef fine(): pass\n'})
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        res = build_map(tmp_path)
    assert "│def fine():" in lines(res)
    assert not caught and not capsys.readouterr().err


@pytest.mark.parametrize("name,source,expected", [
    ("bom.py", "def fine(): pass\n", "│def fine():"),
    ("Bom.cs", "public class Bom\n{\n    public void Go() { }\n}\n", "│public class Bom"),
    ("bom.ps1", "function Get-Bom {\n}\n", "│function Get-Bom {"),
])
def test_files_with_a_bom_give_their_defs(tmp_path, name, source, expected):
    (tmp_path / name).write_text(source, encoding="utf-8-sig")
    res = build_map(tmp_path)
    assert expected in lines(res) and not res["notes"]


TS = """
export class ApiClient extends Base {
  async fetchData(url: string): Promise<Data> {
    return null;
  }
}
export interface Options {
  retries: number;
}
export function load(path: string) {
}
export const handler = async (req, res) => {
};
const helper = (a: number) => a * 2;
type Id = string;
export enum Mode { A, B }
export const Panel = React.memo(function Panel() {
const Svc = require("svc");
"""
CS = """
namespace App.Core
{
    public interface IService
    {
        Task<int> RunAsync(string name);
    }
    public class CoreService : IService
    {
        public CoreService(int n) { }
        public async Task<int> RunAsync(string name)
        {
            var x = Helper(name);
            return x;
        }
        private static int Helper(string s) => s.Length;
        private static readonly (string A, int B) Table = Make();
        private static (string, int) Pair(string s) => (s, 1);
    }
    public record Point(int X, int Y);
    public enum Color { Red }
}
"""
GO = """
package main
type Server struct {
	addr string
}
type Handler interface {
	Serve()
}
func NewServer(addr string) *Server {
	return &Server{}
}
func (s *Server) Run() error {
	return nil
}
"""
RS = """
pub struct Server { port: u16 }
impl Server {
    pub fn new(port: u16) -> Self { Server { port } }
    fn run(&self) {}
}
pub trait Handler { fn handle(&self); }
pub async fn start() {}
"""
JAVA = """
public class Greeter implements Named {
    private final String name;
    public Greeter(String name) { this.name = name; }
    public String greet(String who) {
        return helper(who);
    }
    static int helper(String s) { return 1; }
}
interface Named { String name(); }
public enum Level { LOW, HIGH }
"""
KT = """
class Repo(val db: Db) {
    suspend fun load(id: Int): Item? = db.get(id)
    private fun helper() {}
}
object Registry
data class Item(val id: Int)
fun main() {}
"""
PS = """
function Get-Thing {
    param($x)
}
function Set-Thing($a) { }
filter Only-Odd { }
"""
GD = "class_name Player\nextends Node\nsignal died\nfunc _ready():\n\tpass\nstatic func make(n: int) -> Player:\n\treturn null\nclass Inner:\n\tfunc hit(d):\n\t\tpass\n"
CPP = """
#include <x.h>
struct Point {
    int x;
};
class Widget : public Base {
public:
    void draw(int w);
    int size() const { return 1; }
};
static int add(int a, int b) {
    return a + b;
}
namespace util
{
}
"""
RB = """
module Billing
  class Invoice < Base
    def total(items)
      items.sum
    end
    def self.build(h)
    end
    def paid?
    end
  end
end
"""
PHP = """
<?php
abstract class Repo extends Base {
    public function find($id) {
        return $this->db->get($id);
    }
    private static function make() {}
}
function helper() {}
interface Thing {}
"""
SWIFT = """
public struct Point {
    var x: Int
    public init(x: Int) { self.x = x }
    mutating func move(by d: Int) {}
}
protocol Drawable { func draw() }
final class View: Drawable {
    func draw() {}
}
"""
JS = "export function a() {}\nfunction b(x) { return x; }\n"

CASES = [
    ("api.ts", TS, [
        "export class ApiClient extends Base {",
        "    async fetchData(url: string): Promise<Data> {",
        "export interface Options {",
        "export function load(path: string) {",
        "export const handler = async (req, res) => {",
        "const helper = (a: number) => a * 2;",
        "type Id = string;",
        "export enum Mode { A, B }",
        "export const Panel = React.memo(function Panel() {"], ["return null", "retries", "require"]),
    ("view.tsx", "export function View() { return 1; }\n", ["export function View() { return 1; }"], []),
    ("util.mjs", JS, ["export function a() {}", "function b(x) { return x; }"], []),
    ("Core.cs", CS, [
        "public interface IService",
        "    Task<int> RunAsync(string name);",
        "public class CoreService : IService",
        "    public CoreService(int n) { }",
        "    public async Task<int> RunAsync(string name)",
        "    private static int Helper(string s) => s.Length;",
        "    private static (string, int) Pair(string s) => (s, 1);",
        "public record Point(int X, int Y);",
        "public enum Color { Red }"], ["var x", "return x", "Table"]),
    ("main.go", GO, [
        "type Server struct {", "type Handler interface {",
        "func NewServer(addr string) *Server {", "func (s *Server) Run() error {"], ["return nil", "Serve()"]),
    ("lib.rs", RS, [
        "pub struct Server { port: u16 }", "impl Server {",
        "    pub fn new(port: u16) -> Self { Server { port } }", "    fn run(&self) {}",
        "pub trait Handler { fn handle(&self); }", "pub async fn start() {}"], []),
    ("Greeter.java", JAVA, [
        "public class Greeter implements Named {",
        "    public Greeter(String name) { this.name = name; }",
        "    public String greet(String who) {",
        "    static int helper(String s) { return 1; }",
        "interface Named { String name(); }", "public enum Level { LOW, HIGH }"], ["return helper", "private final"]),
    ("Repo.kt", KT, [
        "class Repo(val db: Db) {", "    suspend fun load(id: Int): Item? = db.get(id)",
        "    private fun helper() {}", "object Registry", "data class Item(val id: Int)",
        "fun main() {}"], []),
    ("tools.ps1", PS, ["function Get-Thing {", "function Set-Thing($a) { }", "filter Only-Odd { }"], ["param"]),
    ("player.gd", GD, [
        "class_name Player", "func _ready():", "static func make(n: int) -> Player:",
        "class Inner:", "    func hit(d):"], ["extends", "signal", "return null"]),
    ("widget.cpp", CPP, [
        "struct Point {", "class Widget : public Base {", "    void draw(int w);",
        "    int size() const { return 1; }", "static int add(int a, int b) {", "namespace util"],
        ["return a + b", "#include", "int x;"]),
    ("billing.rb", RB, [
        "module Billing", "    class Invoice < Base", "        def total(items)",
        "        def self.build(h)", "        def paid?"], ["items.sum"]),
    ("repo.php", PHP, [
        "abstract class Repo extends Base {", "    public function find($id) {",
        "    private static function make() {}", "function helper() {}", "interface Thing {}"], ["return $this"]),
    ("view.swift", SWIFT, [
        "public struct Point {", "    public init(x: Int) { self.x = x }",
        "    mutating func move(by d: Int) {}", "protocol Drawable { func draw() }",
        "final class View: Drawable {", "    func draw() {}"], ["var x"]),
]


NESTED_CS = """
public class Repo
{
    public Task<IEnumerable<User>> GetUsers() { }
    private Dictionary<string, List<int>> Map(int x) { }
}
"""
NESTED_JAVA = """
public class Svc {
    public Map<String, List<Integer>> grouped() {
    }
    public <T extends Comparable<T>> void sort(List<T> xs) {
    }
    @Override public String toString() {
    }
    @GetMapping("/x") public Foo bar(int id) {
    }
}
"""
NESTED_TS = """
type P2<T extends Record<string, unknown>> = T;
export class Bus {
  on(cb: () => void): void {
  }
}
export const enum Dir { Up }
namespace Shapes {
}
"""
GO_GROUP = "package x\ntype (\n\tServer struct {\n\t\taddr string\n\t}\n\tID string\n\t// a comment\n)\n"
NESTED_RS = """
impl<T: Foo<Bar>> Handler<T> for Server<T> {
    fn handle(&self) {}
}
pub type Result<T> = std::result::Result<T, Error>;
macro_rules! square {
}
"""
CASES += [
    ("Nested.cs", NESTED_CS, [
        "    public Task<IEnumerable<User>> GetUsers() { }",
        "    private Dictionary<string, List<int>> Map(int x) { }"], []),
    ("Svc.java", NESTED_JAVA, [
        "    public Map<String, List<Integer>> grouped() {",
        "    public <T extends Comparable<T>> void sort(List<T> xs) {",
        "    @Override public String toString() {",
        '    @GetMapping("/x") public Foo bar(int id) {'], []),
    ("Screen.kt", "@Composable fun Screen(state: State) {\n}\n", ["@Composable fun Screen(state: State) {"], []),
    ("bus.ts", NESTED_TS, [
        "type P2<T extends Record<string, unknown>> = T;", "export class Bus {",
        "    on(cb: () => void): void {", "export const enum Dir { Up }", "namespace Shapes {"], []),
    ("group.go", GO_GROUP, ["type Server struct {", "type ID string"], ["addr", "comment"]),
    ("nested.rs", NESTED_RS, [
        "impl<T: Foo<Bar>> Handler<T> for Server<T> {", "    fn handle(&self) {}",
        "pub type Result<T> = std::result::Result<T, Error>;", "macro_rules! square {"], []),
]


@pytest.mark.parametrize("name,source,expected,absent", CASES, ids=[c[0] for c in CASES])
def test_pattern_extraction_per_language(tmp_path, name, source, expected, absent):
    (tmp_path / name).write_text(source, encoding="utf-8")
    out = lines(build_map(tmp_path, budget_tokens=5000))
    for line in expected:
        assert "│" + line in out, f"missing {line!r} in {out}"
    for text in absent:
        assert not any(text in line for line in out), f"{text!r} should not be shown"


HOSTILE = {
    "nested": "public Task" + "<a, b" * 40_000,
    "open": "type P<" + "<T " * 66_000,
    "spaces": "    public" + " " * 200_000 + "x(",
    "minified": "function a(){" + "var b=c<d>e,f=(g)=>h;" * 9_500,
    "impl": "impl<" + "T: F<" * 40_000,
}


@pytest.mark.parametrize("ext", [".cs", ".java", ".kt", ".ts", ".rs", ".go", ".c", ".swift", ".py"])
def test_patterns_stay_fast_on_hostile_lines(ext):
    for name, line in HOSTILE.items():
        start = time.perf_counter()
        _parse(ext, line + "\n" + line + "\n")
        took = time.perf_counter() - start
        assert took < 1, f"{ext} {name}: {took:.2f}s"


# --- limits and speed ----------------------------------------------------

class Tick:
    """A clock that moves one second per read."""
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        self.t += 1.0
        return self.t


def test_time_budget_cuts_the_scan_and_says_so(tmp_path):
    write(tmp_path, {f"f{i}.py": f"def fn{i}(): pass\n" for i in range(10)})
    res = build_map(tmp_path, time_budget_seconds=3.5, clock=Tick())
    assert 0 < res["files_scanned"] < res["files_total"] == 10
    assert res["truncated"]
    assert any("time budget" in n for n in res["notes"])


def test_the_scan_stops_at_three_quarters_of_the_time_budget(tmp_path):
    # t0 is read at 1 s, then one read per file: files at 1, 2 and 3 s pass, the one at 4 s is past 75% of 4 s.
    write(tmp_path, {f"f{i}.py": f"def fn{i}(): pass\n" for i in range(10)})
    res = build_map(tmp_path, time_budget_seconds=4, clock=Tick())
    assert res["files_scanned"] == 3


class Jump:
    """A clock that stands still for `calls` reads, then jumps far past any budget."""
    def __init__(self, calls):
        self.left = calls

    def __call__(self):
        self.left -= 1
        return 0.0 if self.left >= 0 else 1e6


def test_a_ranking_past_the_deadline_is_cut_and_says_so(tmp_path):
    write(tmp_path, MIXED)
    # t0 plus one read per file, so the clock jumps right after the scan
    res = build_map(tmp_path, clock=Jump(1 + len(MIXED)))
    assert res["files_scanned"] == len(MIXED)
    assert "time budget: ranking was cut short" in res["notes"] and res["truncated"]
    assert res["text"]


def test_file_cap(tmp_path):
    write(tmp_path, {f"f{i}.py": f"def fn{i}(): pass\n" for i in range(10)})
    res = build_map(tmp_path, max_files=3)
    assert res["files_scanned"] == 3 and res["files_total"] == 10
    assert res["truncated"] and any("cap" in n for n in res["notes"])


def six_modules(root):
    write(root, {f"mod{m}/{'deep/' * (i % 3)}f{i:03d}.py": f"def fn_{m}_{i}(): pass\n"
                 for m in "ABCDEF" for i in range(100)})


def test_file_cap_takes_from_every_top_level_folder(tmp_path):
    six_modules(tmp_path)
    res = build_map(tmp_path, max_files=150, budget_tokens=20000)
    per = [sum(p.startswith(f"mod{m}/") for p in paths(res)) for m in "ABCDEF"]
    assert per == [25] * 6
    assert not any("not scanned" in n for n in res["notes"])


def test_a_tight_cap_names_the_folders_it_never_reached(tmp_path):
    six_modules(tmp_path)
    res = build_map(tmp_path, max_files=2)
    assert sorted(paths(res)) == ["modA/f000.py", "modB/f000.py"]
    assert "not scanned: modC, modD, modE, +1 more" in res["notes"]


def test_big_files_are_skipped_with_a_note(tmp_path):
    write(tmp_path, {"small.py": "def s(): pass\n", "big.py": "def b(): pass\n" + "# pad\n" * 400})
    res = build_map(tmp_path, max_file_bytes=1000)
    assert paths(res) == ["small.py"]
    assert any("big.py" in n and "size" in n for n in res["notes"])


def test_cache_reparses_only_changed_files(tmp_path):
    write(tmp_path, {f"f{i}.py": f"def fn{i}(): pass\n" for i in range(4)})
    cache = {}
    first = build_map(tmp_path, cache=cache)
    assert first["files_parsed"] == 4
    second = build_map(tmp_path, cache=cache)
    assert second["files_parsed"] == 0 and second["text"] == first["text"]
    (tmp_path / "f2.py").write_text("def fn2(): pass\ndef extra_one(): pass\n", encoding="utf-8")
    third = build_map(tmp_path, cache=cache)
    assert third["files_parsed"] == 1 and "extra_one" in third["text"]


def test_fifteen_hundred_files_map_within_the_time_budget(tmp_path):
    n = 1500
    for i in range(n):
        j = (i * 7 + 1) % n
        kind = i % 3
        if kind == 0:
            name, src = f"p/m{i}.py", f"def fn_{i}(a, b=1):\n    return fn_{j}(a)\nclass K_{i}:\n    def m(self): pass\n"
        elif kind == 1:
            name, src = f"t/m{i}.ts", f"export function fn_{i}(a) {{ return fn_{j}(a); }}\n"
        else:
            name, src = f"c/M{i}.cs", f"public class K_{i}\n{{\n    public void Run_{i}() {{ fn_{j}(); }}\n}}\n"
        path = tmp_path / name
        path.parent.mkdir(exist_ok=True)
        path.write_text(src, encoding="utf-8")
    res = build_map(tmp_path, time_budget_seconds=60)
    assert res["files_scanned"] == n and not any("time budget" in x for x in res["notes"])
    assert res["files"]


@pytest.mark.skipif(os.name != "nt", reason="directory junctions are a Windows feature")
def test_walk_files_does_not_follow_a_junction_loop(tmp_path):
    from agent_runtime.repomap import walk_files
    for i in range(10):
        folder = tmp_path / f"d{i}"
        folder.mkdir()
        for j in range(10):
            (folder / f"m{j}.py").write_text("x = 1\n", encoding="utf-8")
    try:
        subprocess.run(["cmd", "/c", "mklink", "/J", str(tmp_path / "loop"), str(tmp_path)],
                       check=True, capture_output=True)
    except (OSError, subprocess.CalledProcessError):
        pytest.skip("cannot make a directory junction here")
    start = time.monotonic()
    names = walk_files(str(tmp_path))
    assert time.monotonic() - start < 5  # a loop that never ends is what this catches, not speed
    assert len(names) == 100 and not any(name.startswith("loop") for name in names)


def _walk_tree(tmp_path):
    write(tmp_path, {"a/x.py": "x = 1\n", "a/y.py": "y = 1\n", "b/z.py": "z = 1\n", "node_modules/n.py": "n = 1\n"})
    return [os.path.join("a", "x.py"), os.path.join("a", "y.py"), os.path.join("b", "z.py")]


def test_iter_files_default_walk_is_unchanged(tmp_path):
    from agent_runtime.repomap import iter_files, walk_files
    want = _walk_tree(tmp_path)
    assert list(iter_files(str(tmp_path))) == want == walk_files(str(tmp_path))  # node_modules is pruned


def test_iter_files_calls_on_entry_once_per_folder_and_file_visited(tmp_path):
    from agent_runtime.repomap import iter_files
    _walk_tree(tmp_path)
    calls = []
    list(iter_files(str(tmp_path), on_entry=lambda: calls.append(1)))  # a hook that returns None never stops it
    assert len(calls) == 6  # the root, a and b, then x, y and z; the pruned node_modules is never visited


def test_iter_files_stops_when_on_entry_returns_true(tmp_path):
    from agent_runtime.repomap import iter_files
    want = _walk_tree(tmp_path)
    seen = []

    def stop_at_the_fourth():
        seen.append(1)
        return len(seen) == 4  # the root, a, x.py, then y.py: it is not yielded

    assert list(iter_files(str(tmp_path), on_entry=stop_at_the_fourth)) == want[:1]
    assert len(seen) == 4  # and nothing after it was visited


def test_iter_files_skip_repos_prunes_folders_holding_a_git_entry(tmp_path):
    from agent_runtime.repomap import iter_files
    want = _walk_tree(tmp_path)
    write(tmp_path, {"a/clone/c.py": "c = 1\n", "b/work/.git": "gitdir: elsewhere\n", "b/work/w.py": "w = 1\n"})
    (tmp_path / "a" / "clone" / ".git").mkdir()  # a repo's .git folder, or a worktree's .git file
    walked = list(iter_files(str(tmp_path)))
    assert os.path.join("a", "clone", "c.py") in walked and os.path.join("b", "work", "w.py") in walked
    assert list(iter_files(str(tmp_path), skip_repos=True)) == want
