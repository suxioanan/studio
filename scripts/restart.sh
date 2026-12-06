#!/bin/sh
set -eu
cd "$(dirname "$0")"
./stop.sh
exec ./start.sh
