#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
npm --prefix web ci --cache "$PWD/cache/npm"
npm --prefix web run build
