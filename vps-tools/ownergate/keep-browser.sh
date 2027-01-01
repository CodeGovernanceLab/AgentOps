#!/usr/bin/env bash
# Keeps one Chrome open for all tasks. A Chrome started by a task would end with that task.
set -u
CDP_URL=${OWNERBOX_CDP_URL:-http://localhost:9222/json/version}
while :; do
  curl -fs -o /dev/null "$CDP_URL" || "$BROWSER"
  sleep 3
done
