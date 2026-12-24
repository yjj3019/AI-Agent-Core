"""Golden snapshot of what the MODEL sees: the fixed prompt texts and the schemas of the built-in tools.

A reworded notice or a changed tool description changes model behaviour without any test failing. This test fails on any
change to those texts, shows which ones changed, and passes again after a deliberate update:

    LACORE_UPDATE_GOLDEN=1 python -m unittest test_prompt_surface

Review the diff of tests/golden/prompt_surface.json in the same commit as the change. (Idea after hermes-agent's
tests/ci/test_prompt_surface.py, MIT; written from the description.)"""
import ast
import hashlib
import importlib
import json
import os
import pkgutil
import tempfile
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import lacore  # noqa: E402

GOLDEN = Path(__file__).parent / "golden" / "prompt_surface.json"
SKIP_MODULES = {"lacore.devserver", "lacore.agentbench", "lacore.taskbench"}              # test fixtures and task text, not model-facing prompts


# Texts the model reads that the automatic collection cannot see (a module it skips, or shorter than its length floor).
# Listed by name, so they are pinned whatever their length.
EXPLICIT = (
    "lacore.webui.config.KB_SWITCHED_OFF",            # a tool result after a switch was turned off
    "lacore.goal.REQUIREMENTS_HEADER",                # G7: the requirements block of a goal request
    "lacore.goal.REQUIREMENTS_UNMET",                 # G7: the reason a goal goes on
    "lacore.proactive.SILENT",                        # the reply the model is told to give when there is nothing to report
    "lacore.compress._PIN",                           # label of the pinned latest request in a compressed context
    "lacore.loop.CONTINUE_IN_PLACE",                  # the user turn that resumes a cut-off answer
    "lacore.loop.CONTINUE_NEXT_LINE",
    "lacore.memory._IMG_PLACEHOLDER",                 # what an old image becomes in the history
    "lacore.webui.config.VECTOR_TOOL",                # the name of the vector-search tool in the tool list
    "lacore.probe._TOOL_NAME",                        # the tool name the capability probe asks the model to call
    "lacore.budget._ATT_CLOSE",                       # closes an attachment block in the text the model reads
    "lacore.textcall.INVALID_CALL",                   # name shown in the <tool_result ...> turn after an unusable <tool_call>
    "lacore.webtools.SEARCH_TOOL",                    # the public web tools the model can call
    "lacore.webtools.FETCH_TOOL",
)

_CONSTS: dict[str, str] = {}


def _text_of(node) -> str:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):      # "A" + "B", or CONSTANT + "B"
        return _text_of(node.left) + _text_of(node.right)
    if isinstance(node, ast.Name):
        return _CONSTS.get(node.id, "")
    if isinstance(node, ast.JoinedStr):                       # an f-string: its fixed parts
        return "".join(v.value for v in node.values if isinstance(v, ast.Constant) and isinstance(v.value, str))
    return ""


def inline_texts(source: str) -> list[str]:
    """Long string literals that are written straight into a message the model will read: arguments of `_append_user(...)`
    and the value of a `"content"` key in a dict. Found from the source, so a new notice is caught without anyone remembering
    to turn it into a constant."""
    out = []
    tree = ast.parse(source)
    _CONSTS.clear()
    for node in tree.body:                                   # module-level NAME = "text" constants, so CONSTANT + "..." resolves
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            t = _text_of(node.value)
            if t:
                _CONSTS[node.targets[0].id] = t
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "_append_user":
            out += [_text_of(a) for a in node.args[1:]]
        elif isinstance(node, ast.Dict):
            for k, v in zip(node.keys, node.values):
                if isinstance(k, ast.Constant) and k.value == "content":
                    out.append(_text_of(v))
    return [t for t in out if len(t) >= 40]


def collect() -> dict:
    out: dict = {}
    for mod in sorted(pkgutil.walk_packages(lacore.__path__, "lacore."), key=lambda i: i.name):
        if mod.name in SKIP_MODULES or ".webui" in mod.name:
            continue
        try:
            m = importlib.import_module(mod.name)
        except Exception:
            continue
        for name, value in sorted(vars(m).items()):
            if name.isupper() and not name.startswith("_X") and isinstance(value, str) and len(value) >= 40 \
                    and getattr(m, "__name__", "") == mod.name:
                out[f"{mod.name}.{name}"] = value
    for mod in sorted(pkgutil.iter_modules(lacore.__path__), key=lambda i: i.name):
        if f"lacore.{mod.name}" in SKIP_MODULES or mod.name == "webui":
            continue
        for t in inline_texts((Path(lacore.__path__[0]) / f"{mod.name}.py").read_text("utf-8"))                 if (Path(lacore.__path__[0]) / f"{mod.name}.py").exists() else []:
            out[f"lacore.{mod.name}:inline:{hashlib.sha1(t.encode()).hexdigest()[:8]}"] = t
    for dotted in EXPLICIT:
        mod_name, attr = dotted.rsplit(".", 1)
        out[f"explicit:{dotted}"] = getattr(importlib.import_module(mod_name), attr)
    from lacore.context import PlanBoard, ResultVault
    from lacore.tools import ToolRegistry
    from lacore.webtools import WebTools
    web = {t.name: t for t in WebTools(None).tools()}
    for label, spec in (("recall_result", ResultVault().tool()), ("update_plan", PlanBoard().tool()),
                        ("web_search", web["web_search"]), ("web_fetch", web["web_fetch"])):
        out[f"tool:{label}"] = json.dumps({"description": spec.description, "parameters": spec.parameters}, sort_keys=True,
                                          ensure_ascii=False)
    return out


class PromptSurfaceTests(unittest.TestCase):
    def test_the_model_facing_text_has_not_changed_by_accident(self):
        now = collect()
        if os.environ.get("LACORE_UPDATE_GOLDEN") == "1":
            GOLDEN.parent.mkdir(exist_ok=True)
            GOLDEN.write_text(json.dumps(now, ensure_ascii=False, indent=1, sort_keys=True), "utf-8")
            return
        self.assertTrue(GOLDEN.exists(), "no golden file: run with LACORE_UPDATE_GOLDEN=1 and review it")
        gold = json.loads(GOLDEN.read_text("utf-8"))
        changed = sorted(k for k in set(now) | set(gold) if now.get(k) != gold.get(k))
        self.assertEqual(changed, [], "model-facing text changed: " + ", ".join(changed[:12]) +
                         "  (deliberate? rerun with LACORE_UPDATE_GOLDEN=1 and review the diff)")

    def test_every_explicitly_listed_text_exists_and_is_in_the_golden_file(self):
        gold = json.loads(GOLDEN.read_text("utf-8"))
        for dotted in EXPLICIT:
            mod_name, attr = dotted.rsplit(".", 1)
            text = getattr(importlib.import_module(mod_name), attr)
            self.assertIsInstance(text, str)
            self.assertTrue(text.strip(), dotted)
            self.assertEqual(gold.get(f"explicit:{dotted}"), text, dotted)

    def test_the_collection_is_not_empty(self):
        self.assertGreater(len(collect()), 15)


if __name__ == "__main__":
    unittest.main()
