"""Write the release receipt and APK copy that the Fleet bridge serves to the phone.

    python android/scripts/publish_release.py app/build/outputs/apk/debug/app-debug.apk --out ~/long-haul-releases

The version and signer come from the APK itself (aapt2 and apksigner from the
Android SDK build-tools), never from flags, so the receipt cannot disagree with it.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

PACKAGE_ID = "org.longhaul.android"
KIND = "long-haul-android-release"


def build_tool(name: str) -> str:
    sdk = os.environ.get("ANDROID_HOME") or os.environ.get("ANDROID_SDK_ROOT")
    props = Path(__file__).resolve().parents[1] / "local.properties"
    if not sdk and props.is_file():
        match = re.search(r"^sdk\.dir=(.+)$", props.read_text(encoding="utf-8"), re.MULTILINE)
        sdk = match.group(1).replace("\\\\", "\\").replace(r"\:", ":") if match else None
    if not sdk:
        sys.exit("Set ANDROID_HOME or sdk.dir in android/local.properties.")
    tools = sorted((Path(sdk) / "build-tools").glob("*"), key=lambda p: [int(x) if x.isdigit() else 0 for x in re.split(r"[.-]", p.name)])
    for directory in reversed(tools):
        for suffix in ("", ".exe", ".bat"):
            candidate = directory / f"{name}{suffix}"
            if candidate.is_file():
                return str(candidate)
    sys.exit(f"{name} not found in {sdk}/build-tools")


def run(*command: str) -> str:
    return subprocess.run(command, check=True, capture_output=True, text=True).stdout


def publish(apk: Path, out: Path) -> dict:
    """Copy the APK into ``out/android`` and write its receipt last, atomically. Returns the receipt."""
    badging = run(build_tool("aapt2"), "dump", "badging", str(apk))
    package = re.search(r"package: name='([^']+)' versionCode='(\d+)' versionName='([^']*)'", badging)
    if not package or package.group(1) != PACKAGE_ID:
        sys.exit(f"{apk} is not a {PACKAGE_ID} build.")
    signer = re.search(r"certificate SHA-256 digest: ([0-9a-f]{64})", run(build_tool("apksigner"), "verify", "--print-certs", str(apk)))
    if not signer:
        sys.exit("apksigner did not report exactly one signing certificate.")
    code = int(package.group(2))
    name = f"long-haul-{code}.apk"
    target = out / "android"
    target.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(apk, target / name)
    receipt = {
        "schemaVersion": 1, "kind": KIND, "packageId": PACKAGE_ID, "versionCode": code, "versionName": package.group(3),
        "signerSha256": signer.group(1),
        "apk": {"fileName": name, "sizeBytes": (target / name).stat().st_size,
                "sha256": hashlib.sha256((target / name).read_bytes()).hexdigest()},
    }
    tmp = target / "current.json.tmp"
    tmp.write_text(json.dumps(receipt, indent=2), encoding="utf-8")
    tmp.replace(target / "current.json")
    return receipt


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("apk", type=Path)
    parser.add_argument("--out", type=Path, required=True, help="release directory passed to the bridge as --releases")
    args = parser.parse_args()
    receipt = publish(args.apk, args.out)
    print(f"published {receipt['apk']['fileName']} (signer {receipt['signerSha256'][:12]}...) to {args.out / 'android'}")


if __name__ == "__main__":
    main()
