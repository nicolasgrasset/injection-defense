#!/bin/bash
# Email triage runner — runs triage.py and sends the Signal digest directly.
# No LLM needed. Called by the email triage cron.

set -euo pipefail

WORKSPACE="/Users/nicolas/.openclaw/workspace"
OPENCLAW="/opt/homebrew/bin/openclaw"
SIGNAL_TARGET="+13472797320"

cd "$WORKSPACE"

send_signal() {
  "$OPENCLAW" message send --channel signal --target "$SIGNAL_TARGET" --message "$1"
}

# Run triage and capture output
OUTPUT=$(python3 skills/email-triage/scripts/triage.py --hours 24 2>&1)
EXIT_CODE=$?

if [ $EXIT_CODE -ne 0 ]; then
  send_signal "Email triage failed (exit $EXIT_CODE): $(echo "$OUTPUT" | tail -5)"
  exit 1
fi

# Extract Signal digest block
DIGEST=$(echo "$OUTPUT" | awk '/SIGNAL_DIGEST_START/{found=1; next} /SIGNAL_DIGEST_END/{found=0} found')

if [ -z "$DIGEST" ]; then
  send_signal "Email triage error: no digest in output"
  exit 1
fi

# Send digest
send_signal "$DIGEST"
