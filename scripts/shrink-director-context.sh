#!/bin/sh
# Shrink the director model's context so worker models have room (CodeCrewAgent memory policy).
#
# Why this exists: the host machine runs one large reasoning model (the director) that also
# serves the assistant session. At 1M context it holds ~70 GB RSS, leaving no headroom for
# worker models. CodeCrewAgent's config caps the director at 131072 ctx (~27 GB) — this
# script applies that cap by reloading the model with the bounded context length.
#
# Safety: the model being reloaded may be the one serving the live session. Unloading it
# mid-generation would kill that request, so this script requires the model to report IDLE
# in `lms ps` for SUSTAINED_IDLE seconds (consecutive observations) before unloading, and
# waits at least MIN_DELAY seconds first. Gaps between tool calls within an active turn are
# short; only a genuinely idle session satisfies the sustained gate.
#
# Usage: scripts/shrink-director-context.sh [min_delay_seconds] [model_key] [context_length] [parallel] [sustained_idle_seconds]
# Defaults: 90s delay, qwen/qwen4-35b-a3b, 131072 ctx, parallel 4, 30s sustained idle.

set -u
DELAY="${1:-90}"
MODEL="${2:-qwen/qwen4-35b-a3b}"
CTX="${3:-131072}"
PARALLEL="${4:-4}"
SUSTAINED_IDLE="${5:-30}"
export PATH="$HOME/.lmstudio/bin:$PATH"
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
LOG="$SCRIPT_DIR/../data/shrink-director.log"
mkdir -p "$SCRIPT_DIR/../data"

log() { echo "=== $(date -u +%Y-%m-%dT%H:%M:%SZ) $*" >> "$LOG"; }

log "shrink requested: model=$MODEL ctx=$CTX parallel=$PARALLEL (delay=${DELAY}s, sustained_idle=${SUSTAINED_IDLE}s)"
sleep "$DELAY"

# Require SUSTAINED_IDLE seconds of consecutive IDLE observations (10s apart), up to 20 min.
idle_streak=0
waited=0
IDLE=0
while [ "$waited" -lt 1200 ]; do
    STATUS="$(lms ps 2>/dev/null | awk -v m="$MODEL" '$2 == m {print $3; exit}')"
    if [ "$STATUS" = "IDLE" ]; then
        idle_streak=$((idle_streak + 10))
        if [ "$idle_streak" -ge "$SUSTAINED_IDLE" ]; then
            IDLE=1
            break
        fi
    else
        idle_streak=0
    fi
    sleep 10
    waited=$((waited + 10))
done

if [ "$IDLE" != "1" ]; then
    log "model never sustained IDLE within 1200s — aborting shrink (will not interrupt a busy model)"
    exit 1
fi

log "model sustained IDLE — unloading"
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