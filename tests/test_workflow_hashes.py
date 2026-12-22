from pathlib import Path
import unittest


class WorkflowHashes(unittest.TestCase):
    def test_pip_hashes(self):
        root = Path(__file__).resolve().parents[1]
        path = '.github/pyyaml.txt'
        installs = [line for file in (root / '.github/workflows').glob('*.yml')
                    for line in file.read_text().splitlines() if 'pip install' in line]
        self.assertTrue(installs)
        for line in installs:
            self.assertIn('--require-hashes -r ' + path, line)
        packages = (root / path).read_text().replace('\\\n', '').splitlines()
        self.assertTrue(packages)
        for package in packages:
            self.assertRegex(package, r'^\S+==[0-9.]+(\s+--hash=sha256:[0-9a-f]{64})+$')
