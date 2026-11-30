#!/usr/bin/env bash
#
#  Project:      dfe-infra
#  File:         helm/charts/dfe-toolbox/files/probe.sh
#  Purpose:      Report the toolbox pod's activity for the scale-down check.
#  Language:     Bash
#
#  License:      BUSL-1.1
#  Copyright:    (c) 2026 HYPERI PTY LIMITED
#
#  Runs inside the toolbox pod through kubectl exec and prints three lines:
#  activity= (the epoch the activity file holds, empty when there is none), busy= (1
#  when a live process other than PID 1, a shell or this probe's own exec chain
#  exists, with or without a terminal, so a long query, a log tail or a one-shot
#  kubectl exec all count) and warned= (the token the last notice was written for).
#  A shell is never work in itself: its commands are, and a shell at a prompt is not.
#  Seeing busy writes the current epoch to the activity file, so a command that has
#  just finished leaves the pod a full idle limit.

set -euo pipefail

# The two overrides exist for the table test, which points them at a scratch tree.
readonly PROC_ROOT="${DFE_TOOLBOX_PROC:-/proc}"
readonly STATE_DIR="${DFE_TOOLBOX_STATE:-/tmp}"
readonly ACTIVITY_FILE="${STATE_DIR}/.dfe-toolbox-activity"
readonly WARNED_FILE="${STATE_DIR}/.dfe-toolbox-warned"

# The probe and the process that ran it are recognised by PID, never by name, so a user's own bash is never skipped.
readonly SELF_PID="$$"
readonly PARENT_PID="${PPID}"
# Hops climbed from a process to find the probe among its ancestors.
readonly MAX_DEPTH=16

# One entry per process, indexed by PID.
PIDS=()
COMMS=()
STATES=()
PPIDS=()

read_processes() {
    local dir pid stat rest comm state ppid
    for dir in "${PROC_ROOT}"/[0-9]*; do
        pid="${dir##*/}"
        # A process that exits mid-scan has no stat file left to read.
        IFS= read -r stat 2>/dev/null <"${dir}/stat" || continue
        # The name sits in parentheses and may hold spaces and parentheses, so cut at the first "(" and the last ")".
        comm="${stat#*\(}"
        comm="${comm%\)*}"
        rest="${stat##*\) }"
        read -r state ppid _ <<<"${rest}"
        [[ "${pid}" =~ ^[0-9]+$ && "${ppid}" =~ ^[0-9]+$ ]] || continue
        PIDS+=("${pid}")
        COMMS[pid]="${comm}"
        STATES[pid]="${state}"
        PPIDS[pid]="${ppid}"
    done
}

# True when the probe is the process or one of its ancestors, so its subshells and their commands never read as work.
started_by_probe() {
    local pid="${1}" hops=0
    while ((hops < MAX_DEPTH)); do
        [[ "${pid}" != "${SELF_PID}" ]] || return 0
        pid="${PPIDS[${pid}]:-}"
        [[ -n "${pid}" ]] || return 1
        hops=$((hops + 1))
    done
    return 1
}

counts_as_work() {
    local pid="${1}"
    # PID 1 is the container's main process, and its parent is the probe's parent.
    [[ "${pid}" != 1 && "${pid}" != "${PARENT_PID}" ]] || return 1
    # A zombie is a command that has finished, and the main process never reaps the ones orphaned onto it.
    case "${STATES[${pid}]}" in
        Z | X | x) return 1 ;;
    esac
    case "${COMMS[${pid}]}" in
        sh | bash | dash) return 1 ;;
    esac
    if started_by_probe "${pid}"; then
        return 1
    fi
    return 0
}

main() {
    local activity="" warned="" busy=0 pid

    if [[ -r "${ACTIVITY_FILE}" ]]; then
        activity=$(cat "${ACTIVITY_FILE}" 2>/dev/null || true)
    fi
    # A torn or hand-edited file is no activity, so the idle clock falls back to the pod's start.
    [[ "${activity}" =~ ^[0-9]+$ ]] || activity=""
    if [[ -r "${WARNED_FILE}" ]]; then
        warned=$(cat "${WARNED_FILE}" 2>/dev/null || true)
    fi
    [[ "${warned}" =~ ^[it][0-9]+$ ]] || warned=""

    read_processes
    for pid in ${PIDS[@]+"${PIDS[@]}"}; do
        if counts_as_work "${pid}"; then
            busy=1
            break
        fi
    done

    if ((busy)); then
        activity=$(date +%s)
        # Renamed into place like activity.sh does, and a read-only /tmp skips the write.
        { printf '%s\n' "${activity}" >"${ACTIVITY_FILE}.$$" && mv -f "${ACTIVITY_FILE}.$$" "${ACTIVITY_FILE}"; } 2>/dev/null || true
    fi

    printf 'activity=%s\nbusy=%s\nwarned=%s\n' "${activity}" "${busy}" "${warned}"
}

main
