#!/bin/sh
# Copy shared scripts into every skill that uses them (skills cannot share files portably).
set -e
cd "$(dirname "$0")/.."
S=plugins/insightpro/skills
for skill in find-domain search ideate multi; do
  mkdir -p "$S/$skill/scripts"
  cp src/insightpro.py "$S/$skill/scripts/insightpro.py"
done
# The multi skill copies the ideate skill's vendored upstream tools into each author's workspace.
cp "$S/ideate/scripts/web_search.py" "$S/ideate/scripts/library_client.py" "$S/multi/scripts/"
chmod 755 src/insightpro.py $S/*/scripts/*.py
echo "synced shared scripts into 4 skills"
