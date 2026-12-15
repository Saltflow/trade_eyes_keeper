"""Check or refresh the first-party XBorder source snapshot from TEK."""

import argparse
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[1] / "src/ah_quotes/__init__.py"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "xborder", type=Path, help="XBorder repository root, e.g. ../dsh-xborder"
    )
    parser.add_argument("--write", action="store_true")
    args = parser.parse_args()
    package = args.xborder / "engine/xborder"
    if not (package / "repository.py").is_file():
        parser.error("not an XBorder source tree")
    dest = package / "ah_quotes/__init__.py"
    if args.write:
        dest.parent.mkdir(exist_ok=True)
        dest.write_bytes(SOURCE.read_bytes())
    if not dest.exists() or dest.read_text("utf8") != SOURCE.read_text("utf8"):
        parser.error("shared quotes differ, sync with --write before packaging")
    print("A/H quote source verified")


if __name__ == "__main__":
    main()
