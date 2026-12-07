#!/usr/bin/env bash
set -e
T=$(mktemp -d); git clone --depth 1 https://github.com/urpig/fenxishi-skill.git "$T/r"
mkdir -p ~/.gemini/skills ~/.gemini/commands
cp -r "$T/r/skills/chart-timemachine" ~/.gemini/skills/
cp "$T/r/commands/"*.toml ~/.gemini/commands/
echo "分析施 installed."
