#!/usr/bin/env sh
# Regenerate the hash-pinned dependency locks from requirements*.in.
#
# Existing pins are kept unless an .in file requires a change; pass --upgrade
# (or --upgrade-package NAME) to move to newer releases deliberately.
# CI runs this and fails if the committed locks differ from the result.
#
# Requires uv (installed by requirements-dev.txt).
set -eu
cd "$(dirname "$0")/.."

uv pip compile requirements.in \
    --universal --python-version 3.12 --generate-hashes --quiet \
    --custom-compile-command "scripts/compile-locks.sh" \
    -o requirements.txt "$@"

uv pip compile requirements-dev.in \
    --universal --python-version 3.12 --generate-hashes --quiet \
    -c requirements.txt \
    --custom-compile-command "scripts/compile-locks.sh" \
    -o requirements-dev.txt "$@"
