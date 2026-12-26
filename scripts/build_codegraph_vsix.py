"""Build (and optionally install) the FrostByte CodeGraph .vsix for Antigravity IDE / VS Code.

Zero npm/vsce dependency: packages the extension directory into a standard OPC .vsix archive.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import zipfile
from pathlib import Path

CONTENT_TYPES_XML = """<?xml version="1.0" encoding="utf-8"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
  <Default Extension=".json" ContentType="application/json"/>
  <Default Extension=".js" ContentType="application/javascript"/>
  <Default Extension=".md" ContentType="text/markdown"/>
  <Default Extension=".svg" ContentType="image/svg+xml"/>
  <Default Extension=".vsixmanifest" ContentType="text/xml"/>
</Types>
"""


def build_manifest(pkg: dict) -> str:
    publisher = pkg["publisher"]
    name = pkg["name"]
    version = pkg["version"]
    display_name = pkg.get("displayName", name)
    description = pkg.get("description", "")
    return f"""<?xml version="1.0" encoding="utf-8"?>
<PackageManifest Version="2.0.0" xmlns="http://schemas.microsoft.com/developer/vsx-schema/2011" xmlns:d="http://schemas.microsoft.com/developer/vsx-schema-design/2011">
  <Metadata>
    <Identity Language="en-US" Id="{name}" Version="{version}" Publisher="{publisher}"/>
    <DisplayName>{display_name}</DisplayName>
    <Description xml:space="preserve">{description}</Description>
    <Tags>codegraph,frostbyte,antigravity</Tags>
    <Categories>Other</Categories>
    <GalleryFlags>Public</GalleryFlags>
    <Properties>
      <Property Id="Microsoft.VisualStudio.Code.Engine" Value="{pkg['engines']['vscode']}"/>
      <Property Id="Microsoft.VisualStudio.Code.ExtensionDependencies" Value=""/>
      <Property Id="Microsoft.VisualStudio.Code.ExtensionPack" Value=""/>
      <Property Id="Microsoft.VisualStudio.Code.ExtensionKind" Value="workspace"/>
    </Properties>
  </Metadata>
  <Installation>
    <InstallationTarget Id="Microsoft.VisualStudio.Code"/>
  </Installation>
  <Dependencies/>
  <Assets>
    <Asset Type="Microsoft.VisualStudio.Code.Manifest" Path="extension/package.json" Addressable="true"/>
    <Asset Type="Microsoft.VisualStudio.Services.Content.Details" Path="extension/README.md" Addressable="true"/>
  </Assets>
</PackageManifest>
"""


def build_vsix(ext_dir: Path, out_dir: Path) -> Path:
    pkg = json.loads((ext_dir / "package.json").read_text(encoding="utf-8"))
    out_dir.mkdir(parents=True, exist_ok=True)
    vsix_path = out_dir / f"{pkg['name']}-{pkg['version']}.vsix"
    with zipfile.ZipFile(vsix_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", CONTENT_TYPES_XML)
        zf.writestr("extension.vsixmanifest", build_manifest(pkg))
        for file_path in sorted(ext_dir.rglob("*")):
            if file_path.is_file():
                rel = file_path.relative_to(ext_dir).as_posix()
                zf.write(file_path, f"extension/{rel}")
    return vsix_path


def find_antigravity_cli() -> Path | None:
    local_app = os.environ.get("LOCALAPPDATA", "")
    candidates = [
        Path(local_app) / "Programs" / "Antigravity IDE" / "bin" / "antigravity-ide.cmd",
        Path(local_app) / "Programs" / "Antigravity" / "bin" / "antigravity.cmd",
    ]
    for c in candidates:
        if c.exists():
            return c
    return None


def main() -> int:
    ap = argparse.ArgumentParser(description="Build FrostByte CodeGraph .vsix")
    ap.add_argument("--install", action="store_true", help="Install into Antigravity IDE after building")
    args = ap.parse_args()

    repo_root = Path(__file__).resolve().parent.parent
    ext_dir = repo_root / "extensions" / "frostbyte-codegraph"
    out_dir = repo_root / "extensions" / "dist"
    vsix = build_vsix(ext_dir, out_dir)
    print(f"Built VSIX: {vsix} ({vsix.stat().st_size:,} bytes)")

    if args.install:
        cli = find_antigravity_cli()
        if cli is None:
            print("Antigravity IDE CLI not found; install VSIX manually from Extensions -> Install from VSIX.")
            return 1
        print(f"Installing via {cli} ...")
        res = subprocess.run(
            [str(cli), "--install-extension", str(vsix), "--force"],
            capture_output=True,
            text=True,
            check=False,
        )
        if res.stdout:
            print(res.stdout.strip())
        if res.stderr:
            print(res.stderr.strip(), file=sys.stderr)
        return res.returncode
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
