"""Build a release-signed APK with the key held in Azure Key Vault and publish it.

    python android/scripts/release.py --vault <key-vault-name> \
        --upload https://lhflash3244b5f686.blob.core.windows.net/releases

The signing key never lives in the repository or on disk beyond the build: it is read from
Key Vault into a temporary directory that is deleted afterwards. Needs `az login` with
Key Vault Secrets User on the vault, and Storage Blob Data Contributor on the upload account.
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from publish_release import publish

ANDROID = Path(__file__).resolve().parents[1]
AZ = shutil.which("az") or "az"


def secret(vault: str, name: str) -> str:
    out = subprocess.run([AZ, "keyvault", "secret", "show", "--vault-name", vault, "-n", name, "--query", "value", "-o", "tsv"],
                         check=True, capture_output=True, text=True)
    return out.stdout.strip()


def upload(container: str, path: Path, blob: str) -> None:
    account = container.split("//")[1].split(".")[0]
    name = container.rstrip("/").rsplit("/", 1)[1]
    subprocess.run([AZ, "storage", "blob", "upload", "--auth-mode", "login", "--account-name", account, "-c", name,
                    "-n", blob, "-f", str(path), "--overwrite", "--only-show-errors"], check=True, capture_output=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--vault", required=True)
    parser.add_argument("--upload", help="releases container URL; omit to publish locally only")
    parser.add_argument("--out", type=Path, help="local release directory (default: a temporary one)")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="lh-release-") as work:
        keystore = Path(work) / "release.p12"
        keystore.write_bytes(base64.b64decode(secret(args.vault, "long-haul-android-keystore-b64")))
        env = {**os.environ, "LH_KEYSTORE": str(keystore), "LH_KEYSTORE_PASSWORD": secret(args.vault, "long-haul-android-keystore-password")}
        gradlew = str(ANDROID / ("gradlew.bat" if os.name == "nt" else "gradlew"))
        subprocess.run([gradlew, "assembleRelease", "--console=plain", "-q"], cwd=ANDROID, env=env, check=True)
        apk = ANDROID / "app/build/outputs/apk/release/app-release.apk"
        out = args.out or Path(work) / "release"
        receipt = publish(apk, out)
        if args.upload:
            upload(args.upload, out / "android" / receipt["apk"]["fileName"], f"android/{receipt['apk']['fileName']}")
            upload(args.upload, out / "android" / "current.json", "android/current.json")  # receipt last
        print(json.dumps({"versionCode": receipt["versionCode"], "signer": receipt["signerSha256"][:16], "uploaded": bool(args.upload)}))


if __name__ == "__main__":
    main()
