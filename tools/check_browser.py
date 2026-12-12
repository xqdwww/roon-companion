"""Check browser scripts and inline handlers against the ES2018 release target."""

import json
import os
import re
import subprocess
from html.parser import HTMLParser
from pathlib import Path

from roon_companion.hall import _render_index

STATIC = Path(__file__).resolve().parents[1] / "src" / "roon_companion" / "static"
NODE = os.environ.get("NODE", "node")
UNSUPPORTED_METHODS = re.compile(
    r"\.\s*(?:replaceAll|flat|at|replaceChildren)\s*\(|Object\s*\.\s*fromEntries\b"
)
ES2018_PARSER = """
const fs = require('node:fs');
const acorn = require('internal/deps/acorn/acorn/dist/acorn');
for (const [name, code] of JSON.parse(fs.readFileSync(0, 'utf8'))) {
  try {
    acorn.parse(code, {ecmaVersion: 2018});
  } catch (error) {
    console.error(name + ' ' + error.message);
    process.exitCode = 1;
  }
}
"""


class Scripts(HTMLParser):
    def __init__(self):
        super().__init__()
        self.in_script = False
        self.scripts = []
        self.handlers = []
        self.ids = set()
        self.label_ids = set()

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        if tag == "script":
            self.in_script = not attributes.get("src")
        beginning = self.getpos()[0]
        if element_id := attributes.get("id"):
            if element_id in self.ids:
                raise ValueError(f"Duplicate DOM id {element_id!r} at line {beginning}")
            self.ids.add(element_id)
        self.label_ids.update((attributes.get("aria-labelledby") or "").split())
        for key, value in attrs:
            if key.startswith("on") and value:
                if re.search(r"JSON\.(?:parse|stringify)|\$\{", value):
                    raise ValueError(f"Inline event contains serialized or unescaped data at line {beginning}")
                self.handlers.append((beginning, value))

    def handle_endtag(self, tag):
        if tag == "script":
            self.in_script = False

    def handle_data(self, data):
        if self.in_script and data.strip():
            self.scripts.append(data)


def main():
    sources = []
    pages = [(name, (STATIC / name).read_text(encoding="utf-8")) for name in ("index.html", "display.html")]
    pages += [("hall.py", _render_index()), ("hall.py with guides", _render_index(True, local_audio=True))]
    for name, page in pages:
        parser = Scripts()
        parser.feed(page)
        if missing := parser.label_ids - parser.ids:
            raise ValueError(f"Unresolved aria-labelledby targets in {name}: {', '.join(sorted(missing))}")
        if not parser.scripts:
            raise ValueError(f"No browser script in {name}")
        sources.append((name, "\n".join(parser.scripts), parser.handlers))
    for asset in ("active-guide.js", "volume-controls.js"):
        if not (STATIC / asset).is_file():
            raise ValueError(f"Missing packaged {asset}")
    for path in sorted(STATIC.glob("*.js")):
        sources.append((path.name, path.read_text(encoding="utf-8"), []))

    parse_inputs = []
    for name, code, handlers in sources:
        match = UNSUPPORTED_METHODS.search(code)
        if match:
            raise ValueError(f"Unsupported ES2018 method {match[0]} in {name}")
        result = subprocess.run([NODE, "--check", "-"], input=code, text=True, capture_output=True)
        if result.returncode:
            raise SystemExit(f"node --check failed on {name}\n{result.stderr}")
        parse_inputs.append((name, code))
        parse_inputs.extend((f"{name}:{line}", f"(function(event){{{handler}\n}});")
                            for line, handler in handlers)
    subprocess.run([NODE, "--expose-internals", "-e", ES2018_PARSER],
                   input=json.dumps(parse_inputs), text=True, check=True)
    for name, _, handlers in sources:
        print(f"OK node --check and ES2018: {name} ({len(handlers)} inline handlers)")


if __name__ == "__main__":
    main()
