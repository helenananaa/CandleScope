"""Build the distributable skill ZIP and its manifest (text sources and licence only).

Usage: python3 skills/tools/package_skill.py [OUT_DIR]   (default: output/skill-dist)
"""
import hashlib
import json
from pathlib import Path
import re
import sys
import zipfile

ROOT = Path(__file__).resolve().parents[2]
SKILL = ROOT / "skills/candlescope-local-assistant"
OUT = Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "output/skill-dist"
FILES = ["SKILL.md", "agents/openai.yaml", "references/setup.md", "references/protocol.md",
         "references/recipes.md", "references/chart-tools.md", "scripts/local_mcp.py", "LICENSE"]


def main():
    version = re.search(r'^  version: "([^"]+)"$', (SKILL / "SKILL.md").read_text(encoding="utf-8"), re.M).group(1)
    present = sorted(p.relative_to(SKILL).as_posix() for p in SKILL.rglob("*") if p.is_file() and "__pycache__" not in p.parts)
    if present != sorted(FILES):
        raise SystemExit(f"unexpected skill files: {sorted(set(present) ^ set(FILES))}")
    OUT.mkdir(parents=True, exist_ok=True)
    zip_path = OUT / f"candlescope-local-assistant-{version}.zip"
    entries = []
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as archive:
        for rel in FILES:
            data = (SKILL / rel).read_bytes()
            info = zipfile.ZipInfo(f"candlescope-local-assistant/{rel}", date_time=(2026, 1, 1, 0, 0, 0))
            info.create_system = 3  # Unix, matching the mode bits, on every host
            info.external_attr = (0o755 if rel.endswith(".py") else 0o644) << 16
            info.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(info, data)
            entries.append({"path": rel, "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()})
    blob = zip_path.read_bytes()
    manifest = {"name": "candlescope-local-assistant", "version": version, "requires": "CandleScope desktop >= 1.0.0",
                "files": entries, "zip": {"name": zip_path.name, "bytes": len(blob), "sha256": hashlib.sha256(blob).hexdigest()}}
    (OUT / "bundle-manifest.json").write_text(json.dumps(manifest, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(json.dumps({"zip": str(zip_path), **manifest["zip"]}))


if __name__ == "__main__":
    main()
