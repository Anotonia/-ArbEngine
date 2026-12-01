#!/usr/bin/env bash
set -euo pipefail

if [[ $# -ne 2 ]]; then
  echo "Usage: $0 PATH_TO_ARBENGINE EVIDENCE_DIRECTORY" >&2
  exit 2
fi

binary=$1
evidence_dir=$2
mkdir -p "$evidence_dir"

{
  date -u +%FT%TZ
  uname -smr
  if [[ -r /proc/cpuinfo ]]; then
    awk -F: '/^model name[[:space:]]*:/ { print "CPU:" $2; exit }' /proc/cpuinfo
  elif [[ $(uname -s) == Darwin ]]; then
    sysctl -n machdep.cpu.brand_string
  fi
  "${CXX:-c++}" --version
  if git rev-parse --verify HEAD >/dev/null 2>&1; then
    git log -1 --format='Commit %H'
    if [[ -n $(git status --porcelain) ]]; then
      echo 'Working tree includes changes relative to the commit.'
    fi
  fi
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$binary"
  else
    shasum -a 256 "$binary"
  fi
  echo 'Timing scope: synthetic local route computation; excludes RPC and shadow replay.'
} > "$evidence_dir/benchmark-environment.txt"

"$binary" --mode demo > "$evidence_dir/demo.json"
for hops in 3 4; do
  for trial in 1 2 3; do
    "$binary" --mode bench --tokens 100 --events 10000 --hops "$hops"
  done > "$evidence_dir/benchmark-${hops}hop.jsonl"
done
