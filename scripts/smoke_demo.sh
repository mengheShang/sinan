#!/usr/bin/env bash
# Check that a running demo works for a new user: sign in with the demo login
# and find the fictional items, in the API and on the Dashboard's home page.
# Run it after `docker compose up --build -d` in demo mode. Needs only curl.
set -euo pipefail

API="${API_URL:-http://127.0.0.1:8000}"
WEB="${WEB_URL:-http://127.0.0.1:3000}"
# Public by design, demo mode only (.env.example)
LOGIN='{"username":"demo","password":"sinan-demo"}'
TRIES=30

# Never send the demo login to a live stack
curl -fsS "$API/health" | grep -q '"mode":"demo"' || {
  echo "Not a demo stack: $API" >&2
  exit 1
}

jar="$(mktemp)"
trap 'rm -f "$jar"' EXIT
curl -fsS -c "$jar" -o /dev/null -H 'Content-Type: application/json' -d "$LOGIN" "$API/auth/login"

# The Worker syncs and extracts once the API is healthy, so wait for it
home=""
for _ in $(seq "$TRIES"); do
  home="$(curl -fsS -b "$jar" "$API/home")"
  if grep -q "Homework 3" <<<"$home"; then
    break
  fi
  sleep 2
done

for title in "Homework 3" "Sign up for a project group" "Resume workshop registration"; do
  if ! grep -q "$title" <<<"$home"; then
    echo "Missing from /home: $title" >&2
    exit 1
  fi
done

page="$(curl -fsS -b "$jar" "$WEB/")"
if ! grep -q "Homework 3" <<<"$page"; then
  echo "The Dashboard does not show the demo items" >&2
  exit 1
fi
echo "Demo OK: signed in, and the home page lists the fictional items"
