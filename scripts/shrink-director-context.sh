#!/bin/sh
# Shrink the director model's context so worker models have room (CodeCrewAgent memory policy).
#
# Why this exists: the host machine runs one large reasoning model (the director) that also
# serves the assistant session. At 1M context it holds ~70 GB RSS, leaving no headroom for
# worker models. CodeCrewAgent's config caps the director at 131072 ctx (~27 GB) — this
# script applies that cap by reloading the model with the bounded context length.
#
# Safety: the model being reloaded may be the one serving the live session. Unloading it
# mid-generation would kill that request, so this script waits until `lms ps` reports the
# model IDLE (no in-flight requests) before unloading. A minimum delay gives an in-flight
# assistant turn time to finish; the IDLE poll then guarantees we never interrupt generation.
#
# Usage: scripts/shrink-director-context.sh [min_delay_seconds] [model_key] [context_length] [parallel]
# Defaults: 120s min delay, qwen/qwen4-35b-a3b, 131072 ctx, parallel 4.

set -u
DELAY="${1:-120}"
MODEL="${2:-qwen/qwen4-35b-a3b}"
CTX="${3:-131072}"
PARALLEL="${4:-4}"
export PATH="$HOME/.lmstudio/bin:$PATH"
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
LOG="$SCRIPT_DIR/../data/shrink-director.log"
mkdir -p "$SCRIPT_DIR/../data"

log() { echo "=== $(date -u +%Y-%m-%dT%H:%M:%SZ) $*" >> "$LOG"; }

log "shrink requested: model=$MODEL ctx=$CTX parallel=$PARALLEL (min delay ${DELAY}s, IDLE-gated)"
sleep "$DELAY"

# Wait for the model to go IDLE (up to ~10 minutes), so we never unload mid-generation.
WAITED=0
IDLE=0
while [ "$WAITED" -lt 600 ]; do
    STATUS="$(lms ps 2>/dev/null | awk -v m="$MODEL" '$2 == m {print $3}')"
    if [ "$STATUS" = "IDLE" ]; then
        IDLE=1
        break
    fi
    sleep 5
    WAITED=$((WAITED + 5))
done

if [ "$IDLE" != "1" ]; then
    log "model never reported IDLE within 600s — aborting shrink (will not interrupt a busy model)"
    exit 1
fi

log "model is IDLE — unloading"
lms unload "$MODEL" >> "$LOG" 2>&1 || log "unload reported an error (model may already be gone)"
sleep 3

log "reloading with ctx=$CTX parallel=$PARALLEL"
if lms load "$MODEL" -c "$CTX" --parallel "$PARALLEL" -y >> "$LOG" 2>&1; then
    log "shrink complete"
    lms ps >> "$LOG" 2>&1 || true
else
    log "reload FAILED — check log above; model may need manual reload"
    exit 1
fi