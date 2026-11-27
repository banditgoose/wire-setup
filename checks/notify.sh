#!/bin/bash
# Publish one ntfy message. Usage: notify.sh TITLE PRIORITY TAGS   (body on stdin)
# Config: the file named by NTFY_ENV (default ~/.config/wire-monitor/ntfy.env) with NTFY_URL,
# NTFY_TOPIC and an optional NTFY_TOKEN. The URL (it holds the secret topic) and the token reach
# curl through a config read from a process substitution, so they never appear in the process
# list, and this script never prints them. Exit 0 on HTTP 2xx, 3 when the config is missing.
set -u
NTFY_ENV=${NTFY_ENV:-${XDG_CONFIG_HOME:-$HOME/.config}/wire-monitor/ntfy.env}
title=${1:-wire-monitor}; prio=${2:-default}; tags=${3:-}
[ -r "$NTFY_ENV" ] || { echo "ntfy config missing" >&2; exit 3; }
NTFY_URL=""; NTFY_TOPIC=""; NTFY_TOKEN=""
# shellcheck disable=SC1090
. "$NTFY_ENV"
{ [ -n "$NTFY_URL" ] && [ -n "$NTFY_TOPIC" ]; } || { echo "ntfy config missing" >&2; exit 3; }

# Header values: no newlines, quotes or backslashes; title capped at 100 characters.
title=$(printf '%s' "$title" | tr -d '\r\n"\\' | cut -c1-100)
prio=$(printf '%s' "$prio" | tr -cd 'a-z0-9')
tags=$(printf '%s' "$tags" | tr -cd 'A-Za-z0-9_,-')

body=$(mktemp) || exit 1
trap 'rm -f "$body"' EXIT
head -c 1000 > "$body"

# The URL is NTFY_URL/NTFY_TOPIC; the token (if any) is a Bearer header.
if curl -fsS -m 15 --retry 2 -o /dev/null --data-binary "@$body" -K <(
    printf 'url = "%s/%s"\n' "${NTFY_URL%/}" "$NTFY_TOPIC"
    printf 'header = "Title: %s"\n' "$title"
    printf 'header = "Priority: %s"\n' "$prio"
    [ -n "$tags" ] && printf 'header = "Tags: %s"\n'  "$tags"
    [ -n "$NTFY_TOKEN" ] && printf 'header = "Authorization: Bearer %s"\n' "$NTFY_TOKEN"
    true
  ); then
  exit 0
fi
echo "ntfy publish failed" >&2
exit 1
