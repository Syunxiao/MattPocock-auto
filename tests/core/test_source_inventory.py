import importlib.util
import pathlib
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[2]


class SourceInventoryTests(unittest.TestCase):
    def test_all_captures_hash_target_code_and_prompt_sources_but_ignore_runtime(self):
        modules = []
        for name in ['workflow-coordinator', 'capture-core-flow', 'capture-slice-checks']:
            spec = importlib.util.spec_from_file_location(name, ROOT / 'workflow/core' / (name + '.py'))
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
            modules.append(module)
        with tempfile.TemporaryDirectory() as temporary:
            root = pathlib.Path(temporary)
            for name in ['src/task.py', 'skills/task/SKILL.md', 'config/skills-registry.json', '.auto-development/private.json', 'node_modules/module.js']:
                file = root / name
                file.parent.mkdir(parents=True, exist_ok=True)
                file.write_text('fixture', encoding='utf-8')
            outputs = [module.source_snapshot(root) for module in modules]
            self.assertTrue(all(output == outputs[0] for output in outputs))
            self.assertEqual(set(outputs[0]), {'src/task.py', 'skills/task/SKILL.md', 'config/skills-registry.json'})
            (root / 'src/task.py').write_text('changed', encoding='utf-8')
            self.assertNotEqual(outputs[0]['src/task.py'], modules[0].source_snapshot(root)['src/task.py'])
