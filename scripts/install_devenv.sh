#!/usr/bin/env bash
set -euo pipefail

# Bootstrap both jobs from the same Nixpkgs source as the environment.
# A missing or changed lock entry must never fall back to a rolling channel.
rev=$(jq -er '.nodes["nixpkgs-src"].locked
  | select(.type == "github" and .owner == "NixOS" and .repo == "nixpkgs")
  | .rev' devenv.lock)
[[ "$rev" =~ ^[0-9a-f]{40}$ ]] || { echo "Invalid locked Nixpkgs revision" >&2; exit 1; }
nix profile add "github:NixOS/nixpkgs/$rev#devenv"
devenv --version
