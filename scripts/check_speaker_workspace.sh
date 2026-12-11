#!/bin/sh
# Local acceptance tests for Studio Voice. No real credentials or speaker recordings.
set -eu
cd "$(dirname "$0")/.."

export PYTHONDONTWRITEBYTECODE=1
export PYTHONPATH="$PWD/src"
.venv/bin/python -m unittest discover -s tests -q
.venv/bin/python scripts/test_speaker_diarization.py -q
if [ -n "${STUDIO_VUE_TSC:-}" ]; then
    (
        cd web
        "$STUDIO_VUE_TSC" --noEmit --strict --skipLibCheck --target ES2022 --lib ES2022,DOM,DOM.Iterable \
            --module ESNext --moduleResolution Bundler src/*.vue src/*.ts
    )
fi
npm --prefix web run build
(
    cd web
    node --test --test-concurrency=1 tests/*.test.mjs
)
git diff --check

if [ "${1:-}" = "--real-model" ]; then
    if [ "$(uname -s)" != Darwin ]; then
        printf '%s\n' 'The real-model smoke fixtures use built-in macOS test voices.' >&2
        exit 2
    fi
    model="${STUDIO_TEST_SPEAKER_MODEL:-models/speaker/campplus.onnx}"
    .venv/bin/python scripts/smoke_speaker_macos.py "$model"
    .venv/bin/python scripts/smoke_speaker_profiles_macos.py "$model"
fi
