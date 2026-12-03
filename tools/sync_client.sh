#!/bin/sh
# Copy the canonical client into every skill that uses it (skills cannot share files portably).
set -e
cd "$(dirname "$0")/.."
for skill in find-domain search ideate; do
  mkdir -p "plugins/insightpro/skills/$skill/scripts"
  cp src/insightpro.py "plugins/insightpro/skills/$skill/scripts/insightpro.py"
  chmod 755 "plugins/insightpro/skills/$skill/scripts/insightpro.py"
done
chmod 755 plugins/insightpro/skills/ideate/scripts/*.py src/insightpro.py
echo "synced src/insightpro.py into 3 skills"
