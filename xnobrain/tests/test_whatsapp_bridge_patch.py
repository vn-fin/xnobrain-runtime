"""The image build patches the pinned Hermes WhatsApp bridge."""

import subprocess
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "runtime/patch-whatsapp-bridge.sh"
IMPORT = "import { makeWASocket, fetchLatestBaileysVersion, x } from '@whiskeysockets/baileys';\n"
RESOLVER = "const getWAVersion = createVersionResolver(fetchLatestBaileysVersion);\n"


class WhatsAppBridgePatchTests(unittest.TestCase):
    def patch(self, source: str) -> tuple[int, str]:
        with tempfile.TemporaryDirectory() as directory:
            bridge = Path(directory) / "bridge.js"
            bridge.write_text(source, encoding="utf-8")
            result = subprocess.run(["sh", SCRIPT, directory], check=False, timeout=10)
            return result.returncode, bridge.read_text(encoding="utf-8")

    def test_uses_the_whatsapp_web_version(self) -> None:
        code, patched = self.patch(IMPORT + RESOLVER)
        self.assertEqual(code, 0)
        self.assertNotIn("fetchLatestBaileysVersion", patched)
        self.assertIn("await fetchLatestWaWebVersion();", patched)
        self.assertIn("if (!result.isLatest) throw", patched)

    def test_changed_upstream_source_fails_without_editing(self) -> None:
        for source in (IMPORT, RESOLVER, "// rewritten\n"):
            with self.subTest(source=source):
                code, patched = self.patch(source)
                self.assertNotEqual(code, 0)
                self.assertEqual(patched, source)


if __name__ == "__main__":
    unittest.main()
