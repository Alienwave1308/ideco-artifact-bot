#!/bin/sh
# Explicit local synthetic stand. Does not install software or read .env.
set -eu
task_root=$(CDPATH= cd -- "$(dirname -- "$0")/../.." && pwd)
if [ ! -x "$task_root/.venv/bin/python" ]; then
  printf '%s\n' 'Create the project virtualenv from requirements-dev.lock first.' >&2
  exit 1
fi
cd "$task_root"
exec "$task_root/.venv/bin/python" -m evaluation.rehearsal "$@"
