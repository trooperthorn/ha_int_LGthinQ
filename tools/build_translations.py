"""Build translations/en.json from strings.json with [%key:...%] references resolved.

Home Assistant serves a custom integration only its translations/<language>.json
files; strings.json is never read at runtime. Core resolves references such as
[%key:common::state::off%] when it builds its own translations, so this script
does the same for this integration.

Usage, from the repository root, in an environment where the target
homeassistant release is installed (for example the CI test environment):

    python tools/build_translations.py

or against a core source checkout:

    python tools/build_translations.py --core ~/repos/ha-core-reference/homeassistant

tests/test_translations.py fails when strings.json and en.json drift apart.
"""

import argparse
import json
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[1] / "custom_components/lg_thinq_extended"
DOMAIN = ROOT.name
REFERENCE = re.compile(r"\[%key:([a-z0-9_:]+)%\]")


def _core_dir(argument: str | None) -> Path:
    if argument:
        return Path(argument).expanduser()
    import homeassistant  # noqa: PLC0415 - only needed without --core

    return Path(homeassistant.__file__).parent


def build(core: Path) -> str:
    """Return the en.json text for the current strings.json."""
    strings = json.loads((ROOT / "strings.json").read_text(encoding="utf-8"))
    common = json.loads((core / "strings.json").read_text(encoding="utf-8"))["common"]
    cache: dict[str, dict] = {DOMAIN: strings}

    def component(domain: str) -> dict:
        if domain not in cache:
            path = core / "components" / domain / "strings.json"
            cache[domain] = json.loads(path.read_text(encoding="utf-8"))
        return cache[domain]

    def lookup(reference: str, depth: int) -> str:
        parts = reference.split("::")
        if parts[0] == "common":
            node, rest = common, parts[1:]
        elif parts[0] == "component":
            node, rest = component(parts[1]), parts[2:]
        else:
            raise KeyError(reference)
        for part in rest:
            node = node[part]
        if not isinstance(node, str):
            raise KeyError(reference)
        return resolve(node, depth + 1)

    def resolve(value: str, depth: int = 0) -> str:
        if depth > 10:
            raise RecursionError(f"Reference loop at {value}")
        return REFERENCE.sub(lambda match: lookup(match.group(1), depth), value)

    def walk(node):
        if isinstance(node, dict):
            return {key: walk(value) for key, value in node.items()}
        return resolve(node) if isinstance(node, str) else node

    return json.dumps(walk(strings), indent=2, ensure_ascii=False) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--core", help="homeassistant package directory of a core checkout")
    parser.add_argument("--check", action="store_true",
                        help="exit non-zero if en.json is out of date instead of writing it")
    args = parser.parse_args()
    text = build(_core_dir(args.core))
    target = ROOT / "translations" / "en.json"
    if args.check:
        current = target.read_text(encoding="utf-8") if target.exists() else ""
        raise SystemExit(0 if current == text else f"{target} is out of date")
    target.parent.mkdir(exist_ok=True)
    target.write_text(text, encoding="utf-8", newline="\n")
    print(f"Wrote {target.relative_to(ROOT.parents[1])}")


if __name__ == "__main__":
    main()
