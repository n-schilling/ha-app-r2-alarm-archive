#!/bin/bash
# Runs ruff or shellcheck in the one version pinned for it, so CI and
# scripts/check.sh on any computer judge alike: the installed one only if it is
# exactly that version, else ruff through uvx and shellcheck in its container.
#
# The version of ruff stands in requirements_test.txt, where Dependabot keeps it
# current; that of shellcheck stands below, with the digest of its image.
#
# Usage, from the repository's root:
#   .github/scripts/pinned.sh ruff|shellcheck <arguments...>
#
# Shared: unchanged in every repository.
set -euo pipefail

readonly SHELLCHECK=0.12.0
readonly SHELLCHECK_IMAGE=koalaman/shellcheck:v${SHELLCHECK}@sha256:58f379f5dc85dd049c9795f66706745f7cf9c8638f5149f4a5b87c0d42de4149

tool=${1:?usage: pinned.sh ruff|shellcheck <arguments...>}
shift
case "$tool" in
    ruff)
        version=$(sed -n 's/^ruff==//p' requirements_test.txt)
        for ruff in .venv/bin/ruff ruff; do
            if [[ "$("$ruff" --version 2> /dev/null)" == "ruff $version" ]]; then
                exec "$ruff" "$@"
            fi
        done
        command -v uvx > /dev/null || { echo "ruff $version is not installed, and there is no uvx to fetch it" >&2; exit 2; }
        exec uvx "ruff==$version" "$@"
        ;;
    shellcheck)
        if [[ "$(shellcheck --version 2> /dev/null)" == *"version: $SHELLCHECK"$'\n'* ]]; then
            exec shellcheck "$@"
        fi
        command -v docker > /dev/null || { echo "shellcheck $SHELLCHECK is not installed, and there is no Docker to run it" >&2; exit 2; }
        exec docker run --rm -v "$PWD:/mnt:ro" -w /mnt "$SHELLCHECK_IMAGE" "$@"
        ;;
    *)
        echo "unknown tool $tool" >&2
        exit 2
        ;;
esac
