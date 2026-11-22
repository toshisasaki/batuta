#!/usr/bin/env bash
set -euo pipefail

echo "Initializing Batuta repository..."
if [ ! -d ".git" ]; then
    git init -b main
    git add .
    git commit -m "chore: initial Batuta foundation with living codebase memory"
    echo "Git repository initialized on branch 'main'."
fi

echo "Batuta workspace ready."
