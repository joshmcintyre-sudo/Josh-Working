#!/bin/sh
# Re-pin every package to its newest release, with hashes. Run the tests before you commit the result.
cd "$(dirname "$0")/.." || exit 1
for f in requirements requirements-dev; do
  uv pip compile "$f.in" --universal --python-version 3.13 --generate-hashes --no-header --upgrade -q -o "$f.txt" || exit 1
done
