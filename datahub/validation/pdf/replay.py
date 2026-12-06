"""Replay local PDF acceptance samples and write one JSON artifact per report."""

import argparse
from dataclasses import asdict
import json
from pathlib import Path
import re

from datahub.parsers.pdf_text import parse_pdf


def main() -> int:
    cli = argparse.ArgumentParser()
    cli.add_argument("root", type=Path)
    cli.add_argument("output", type=Path)
    cli.add_argument("--manifest", type=Path, default=Path(__file__).with_name("samples.json"))
    args = cli.parse_args()
    manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
    args.output.mkdir(parents=True, exist_ok=True)
    completed = True
    for sample in manifest:
        code = sample["info_code"]
        original = (args.root / sample["path"]).resolve()
        if not re.fullmatch(r"AP[0-9]+", code) or not original.is_relative_to(args.root.resolve()):
            cli.error(f"invalid sample identity or path: {code}")
        result = parse_pdf(original)
        if result.sha256 is not None and parse_pdf(original.read_bytes()) != result:
            raise RuntimeError(f"non-repeatable extraction: {code}")
        payload = {"source": sample, "document": asdict(result)}
        (args.output / f"{code}.json").write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        counts = [sum(page.status == state for page in result.pages)
                  for state in ("text", "no_text", "failed")]
        completed &= result.status == "complete"
        print(code, result.page_count, *counts, result.status)
    return 0 if completed else 1


if __name__ == "__main__":
    raise SystemExit(main())
