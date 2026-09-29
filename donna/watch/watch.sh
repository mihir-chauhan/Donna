#!/bin/bash
# Donna's task watcher (idea from Firstmate): zero tokens - bash + sqlite3, no LLM.
# launchd runs it every 5 minutes (the task-watch launch agent: python -m donna agents install). It reads
# the task engine's state (tasks.db + task_logs) and pings the person only when
# a task
#   - stalls: running, but no log line and no file change in its folder or
#     worktrees for STALL_MIN minutes (once per quiet spell),
#   - needs them: waiting for their answer / OK for more than NEEDS_MIN minutes
#     (once per question; the engine already texted when it asked),
#   - finishes without its text going out (the engine texts every result itself
#     and logs "notified"; this only catches the ones it missed).
# Optionally (DONNA_WATCH_NIGHTLY_DIR set) it also keeps a nightly launchd job
# restart-proof (e.g. a Claude Code self-update that writes state.json with
# "last_ok"): if a night's run didn't happen (Mac off or crashed at 3am), it
# kickstarts it once (the job needs its own lock and once-a-day guard), and
# pings if it still hasn't succeeded a few hours later.
#
# Pings go to Donna's supervision inbox (supervise.py; with task_updates =
# "live", a reminder due now that the daemon texts). Everything it decides
# is logged to $STATE/watch.log.
#
# Env overrides (tests): DONNA_WATCH_DATA, DONNA_WATCH_AJAP, DONNA_WATCH_STATE,
# DONNA_WATCH_NOW, DONNA_WATCH_STALL_MIN, DONNA_WATCH_NEEDS_MIN,
# DONNA_WATCH_NOTIFY (command run as: CMD person text), DONNA_WATCH_NIGHTLY_DIR,
# DONNA_WATCH_NIGHTLY_LABEL, DONNA_WATCH_NIGHTLY_PERSON, DONNA_WATCH_KICK (command run
# instead of launchctl kickstart).
set -u
# The repo this script is in (donna/watch/watch.sh -> the repo root).
AJAP=${DONNA_WATCH_AJAP:-$(cd "$(dirname "$0")/../.." && pwd)}
# The python with Donna's requirements: DONNA_WATCH_PYTHON, else the repo's
# .venv (bootstrap.sh makes it), else python3 on PATH.
PY="${DONNA_WATCH_PYTHON:-$AJAP/.venv/bin/python}"
[ -x "$PY" ] || PY="$(command -v python3)"
DATA=${DONNA_WATCH_DATA:-$AJAP/data/donna}
STATE=${DONNA_WATCH_STATE:-$DATA/watch}
DB=$DATA/tasks.db
NOW=${DONNA_WATCH_NOW:-$(date +%s)}
STALL_MIN=${DONNA_WATCH_STALL_MIN:-90}
NEEDS_MIN=${DONNA_WATCH_NEEDS_MIN:-180}
FINISH_GRACE=300
NIGHTLY_DIR=${DONNA_WATCH_NIGHTLY_DIR:-}
NIGHTLY_LABEL=${DONNA_WATCH_NIGHTLY_LABEL:-com.donna.nightly-skills}
NIGHTLY_PERSON=${DONNA_WATCH_NIGHTLY_PERSON:-}
NIGHTLY_DUE_HOUR=5        # the 3am run should be done by 5
NIGHTLY_GIVEUP_HOUR=9     # still not done by 9: tell them

mkdir -p "$STATE/sent"
log() { echo "$(date -r "$NOW" '+%F %T') $*" >> "$STATE/watch.log"; }

# once KEY: true the first time only (marker files in $STATE/sent).
once() {
  local f="$STATE/sent/$(echo "$1" | tr -c 'A-Za-z0-9_.-' '_')"
  [ -e "$f" ] && return 1
  : > "$f"
  return 0
}

ping_person() {  # person text
  log "PING $1: $2"
  if [ -n "${DONNA_WATCH_NOTIFY:-}" ]; then
    $DONNA_WATCH_NOTIFY "$1" "$2"
    return
  fi
  # Check-ins stay inside Donna: they go to her supervision inbox (the
  # control loop acts, the 2-hourly status sums up); task_updates = "live"
  # texts them as a reminder instead.
  (cd "$AJAP" && "$PY" - "$1" "$2" <<'PY'
import datetime as dt, sys
from donna import supervise
if supervise.mode() != "live":
    supervise.inbox("task-watch", "check-in", sys.argv[2], person=sys.argv[1])
    sys.exit(0)
from donna._cap_notes import add_reminder
due = (dt.datetime.now() + dt.timedelta(minutes=1)).strftime("%Y-%m-%d %H:%M")
add_reminder(sys.argv[1], "Task watch: " + sys.argv[2], due=due)
PY
  ) >> "$STATE/watch.log" 2>&1 || log "ping failed"
}

mtime() { stat -f %m "$1" 2>/dev/null || echo 0; }

# Anything written under DIR in the last N minutes, by the real clock (skips .git / deps).
recent_file() {  # dir minutes
  [ -d "$1" ] || return 1
  [ -n "$(find "$1" \( -name .git -o -name node_modules -o -name .venv -o -name __pycache__ \) -prune \
          -o -type f -mmin "-$2" -print 2>/dev/null | head -1)" ]
}

q() { sqlite3 -cmd ".timeout 5000" -separator $'\x1f' "$DB" "$1" 2>>"$STATE/watch.log"; }

# ----------------------------------------------------------------- engine tasks
watch_tasks() {
  [ -f "$DB" ] || return 0
  local wt_col="'[]'"
  q "pragma table_info(tasks)" | grep -q $'\x1fworktrees\x1f' && wt_col="worktrees"
  local daemon_up=1 lockpid
  lockpid=$(head -1 "$DATA/donna.lock" 2>/dev/null | tr -dc 0-9)
  if [ -z "$lockpid" ] || ! kill -0 "$lockpid" 2>/dev/null; then daemon_up=0; fi

  local first=0
  [ -e "$STATE/baseline" ] || first=1

  local rows
  rows=$(q "select id, person_id, state, cast(updated as int),
              replace(replace(title, char(10), ' '), char(31), ' '), folder,
              replace(replace(coalesce(pending_question, ''), char(10), ' '), char(31), ' '),
              (select group_concat(json_extract(value, '\$.path'), ':') from json_each($wt_col))
            from tasks
            where state in ('queued', 'running', 'waiting_input', 'waiting_approval')
               or updated > $NOW - 3 * 86400")
  local id person state updated title folder question wts
  while IFS=$'\x1f' read -r id person state updated title folder question wts; do
    [ -n "$id" ] || continue
    local tlog="$DATA/task_logs/$id.jsonl"
    case "$state" in
      running)
        [ "$daemon_up" = 1 ] || continue        # Donna restarts and resumes it herself
        local last=$updated lm
        lm=$(mtime "$tlog"); [ "$lm" -gt "$last" ] && last=$lm
        [ $(( NOW - last )) -ge $(( STALL_MIN * 60 )) ] || continue
        local busy=0 d
        recent_file "$folder" "$STALL_MIN" && busy=1
        if [ "$busy" = 0 ] && [ -n "$wts" ]; then
          for d in ${wts//:/ }; do recent_file "$d" "$STALL_MIN" && busy=1; done
        fi
        [ "$busy" = 1 ] && continue
        # The proactive loop (proactive.py) already nudged / restarted it.
        [ -e "$DATA/proactive/handled/$id" ] && continue
        # One ping per quiet spell: any new log line starts a new one.
        once "stall-$id-$last" && ping_person "$person" \
          "\"$title\" looks stuck: no progress for $(( (NOW - last) / 60 )) min (task $id). Ask me for its status, or tell me to restart or cancel it."
        ;;
      waiting_input|waiting_approval)
        [ $(( NOW - updated )) -ge $(( NEEDS_MIN * 60 )) ] || continue
        local what="an answer"; [ "$state" = waiting_approval ] && what="your OK"
        once "needs-$id-$updated" && ping_person "$person" \
          "\"$title\" is still waiting for $what (task $id)${question:+: $question}"
        ;;
      done|failed)
        local key="fin-$id-$updated"
        if [ "$first" = 1 ]; then once "$key"; continue; fi
        [ -e "$STATE/sent/$key" ] && continue
        [ $(( NOW - updated )) -ge $FINISH_GRACE ] || continue
        # Only tasks run by the new engine log "notified"; skip older ones.
        grep -q '"engine": 2' "$tlog" 2>/dev/null || { once "$key"; continue; }
        # The finish's own text: a "notified" line after the last "run".
        if tail -r "$tlog" 2>/dev/null | awk '/"event": "notified"/{f=1; exit} /"event": "run"/{exit} END{exit !f}'; then
          once "$key"; continue
        fi
        once "$key" && ping_person "$person" "\"$title\" finished ($state) but its result text didn't go out (task $id). Ask me for its status to get the result."
        ;;
    esac
  done <<< "$rows"
  [ "$first" = 1 ] && : > "$STATE/baseline" && log "baseline set"
  [ "$daemon_up" = 1 ] || log "Donna daemon not running (launchd restarts it; tasks resume on start)"
}

# ------------------------------------------------------------- nightly-skills
owner() {  # the owner id in people.json (who nightly pings go to)
  [ -n "$NIGHTLY_PERSON" ] && { echo "$NIGHTLY_PERSON"; return; }
  (cd "$AJAP" && "$PY" -c 'from donna import persons; print(persons.owner())' 2>/dev/null) \
    || echo "me"
}

watch_nightly() {
  [ -n "$NIGHTLY_DIR" ] || return 0
  local st="$NIGHTLY_DIR/state.json"
  [ -f "$st" ] || return 0
  local hour today expected last_ok
  hour=$(date -r "$NOW" +%H); hour=$((10#$hour))
  today=$(date -r "$NOW" +%F)
  [ "$hour" -ge "$NIGHTLY_DUE_HOUR" ] || return 0     # tonight's run isn't due yet
  expected=$today
  last_ok=$(grep -o '"last_ok": *"[0-9-]*"' "$st" | grep -o '[0-9]\{4\}-[0-9-]*')
  [[ "$last_ok" < "$expected" ]] || return 0
  if once "nightly-kick-$expected"; then
    log "nightly-skills: no successful run for $expected (last ok ${last_ok:-never}); kickstarting"
    if [ -n "${DONNA_WATCH_KICK:-}" ]; then
      $DONNA_WATCH_KICK "$NIGHTLY_LABEL"
    else
      launchctl kickstart "gui/$(id -u)/$NIGHTLY_LABEL" >> "$STATE/watch.log" 2>&1 \
        || log "kickstart failed (is $NIGHTLY_LABEL loaded?)"
    fi
  elif [ "$hour" -ge "$NIGHTLY_GIVEUP_HOUR" ]; then
    once "nightly-miss-$expected" && ping_person "$(owner)" \
      "last night's Claude Code self-update (nightly-skills) didn't complete, even after a retry. Log: $NIGHTLY_DIR/logs/nightly.log"
  fi
}

watch_tasks
watch_nightly
find "$STATE/sent" -type f -mtime +30 -delete 2>/dev/null
exit 0
