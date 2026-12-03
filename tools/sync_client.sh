#!/bin/sh
# Copy shared scripts into every skill that uses them (skills cannot share files portably).
set -e
cd "$(dirname "$0")/.."
S=plugins/insightpro/skills
for skill in find-domain search ideate multi team; do
  mkdir -p "$S/$skill/scripts"
  cp src/insightpro.py "$S/$skill/scripts/insightpro.py"
done
# multi and team copy the ideate skill's vendored upstream tools into each author's workspace.
for skill in multi team; do
  cp "$S/ideate/scripts/web_search.py" "$S/ideate/scripts/library_client.py" "$S/$skill/scripts/"
done
# team drives the same orchestrator (team-prepare / team-collect) and templates as multi.
mkdir -p "$S/team/references"
cp "$S/multi/scripts/multi.py" "$S/team/scripts/multi.py"
cp "$S"/multi/references/*.md "$S/team/references/"
chmod 755 src/insightpro.py $S/*/scripts/*.py
echo "synced shared scripts into 5 skills"
