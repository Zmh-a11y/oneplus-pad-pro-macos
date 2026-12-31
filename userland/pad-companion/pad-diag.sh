#!/bin/sh
# SPDX-License-Identifier: BSD-2-Clause-Patent
# 一加平板 Pro（OPD2404 / OPD2403）免 sudo 只读全链路硬件诊断脚本（POSIX sh 兼容）。
# 仅读取非特权内核 sysctl 与用户态偏好，不修改任何系统状态、不采集账户或 Wi-Fi 凭据。

set -eu

SYSCTL_BIN="${PAD_DIAG_SYSCTL_BIN:-sysctl}"
DEFAULTS_BIN="${PAD_DIAG_DEFAULTS_BIN:-defaults}"
IOREG_BIN="${PAD_DIAG_IOREG_BIN:-ioreg}"
JSON_MODE=0
CHECK_MODE=0

print_usage() {
    printf '%s\n' \
        "Usage: pad-diag.sh [--json|--check] [-h|--help]" \
        "" \
        "Read-only hardware diagnostics for OnePlus Pad Pro (OPD2404 / OPD2403)." \
        "  --json    Output full telemetry as a single-line JSON object" \
        "  --check   Print concise subsystem readiness summary" \
        "Requires no sudo and collects no credentials."
}

while [ "$#" -gt 0 ]; do
    case "$1" in
        --json)
            JSON_MODE=1
            ;;
        --check)
            CHECK_MODE=1
            ;;
        -h|--help)
            print_usage
            exit 0
            ;;
        *)
            printf 'pad-diag: unknown option: %s\n' "$1" >&2
            print_usage >&2
            exit 2
            ;;
    esac
    shift
done

if [ "$JSON_MODE" -eq 1 ] && [ "$CHECK_MODE" -eq 1 ]; then
    printf 'pad-diag: --json and --check are mutually exclusive\n' >&2
    exit 2
fi

read_sysctl() {
    key="$1"
    val=$("$SYSCTL_BIN" -n "$key" 2>/dev/null || true)
    # 折叠多行为单行空格分隔并去除首尾空白
    printf '%s' "$val" | tr '\r\n' '  ' | sed 's/^[[:space:]]*//; s/[[:space:]]*$//'
}

read_default() {
    domain="$1"
    key="$2"
    val=$("$DEFAULTS_BIN" read "$domain" "$key" 2>/dev/null || true)
    printf '%s' "$val" | tr '\r\n' '  ' | sed 's/^[[:space:]]*//; s/[[:space:]]*$//'
}

read_powerd_default() {
    key="$1"
    val=$("$DEFAULTS_BIN" -currentHost read /Library/Preferences/org.opd2404.powerd "$key" 2>/dev/null || true)
    val=$(printf '%s' "$val" | tr '\r\n' '  ' | sed 's/^[[:space:]]*//; s/[[:space:]]*$//')
    if [ -n "$val" ]; then
        printf '%s' "$val"
        return 0
    fi
    if [ -n "$PLATFORM_UUID" ]; then
        set -- "/Library/Preferences/ByHost/org.opd2404.powerd.$PLATFORM_UUID.plist"
    else
        set -- /Library/Preferences/ByHost/org.opd2404.powerd.*.plist
    fi
    for bh in "$@"; do
        [ -f "$bh" ] || continue
        bh_domain=${bh%.plist}
        val=$(read_default "$bh_domain" "$key")
        if [ -n "$val" ]; then
            printf '%s' "$val"
            return 0
        fi
    done
    read_default "/Library/Preferences/org.opd2404.powerd" "$key"
}

read_companion_default() {
    key="$1"
    val=$(read_default "pad-companion" "$key")
    if [ -n "$val" ]; then
        printf '%s' "$val"
        return 0
    fi
    read_default "org.opd2404.companion" "$key"
}

json_escape() {
    printf '%sX' "$1" | LC_ALL=C awk '
        BEGIN {
            for (i = 1; i < 32; i++) {
                ord[sprintf("%c", i)] = i
            }
            raw = ""
            first = 1
        }
        {
            if (!first) raw = raw "\n"
            first = 0
            raw = raw $0
        }
        END {
            s = substr(raw, 1, length(raw) - 1)
            n = length(s)
            for (i = 1; i <= n; i++) {
                c = substr(s, i, 1)
                if (c == "\\") printf "\\\\"
                else if (c == "\"") printf "\\\""
                else if (c in ord) printf "\\u%04x", ord[c]
                else printf "%s", c
            }
        }
    '
}

PEN_STATUS=$(read_sysctl "hw.opd2404_pen_status")
if [ -z "$PEN_STATUS" ]; then
    PEN_STATUS=$(read_sysctl "hw.opd2404_pencil_status")
fi
PANEL_HZ=$(read_sysctl "hw.opd2404_panel_hz")
PANEL_AUTO_MIN_HZ=$(read_sysctl "hw.opd2404_panel_auto_min_hz")
CHARGE_LIMIT_PCT=$(read_sysctl "hw.opd2404_charge_limit_pct")
CHARGE_POLICY=$(read_sysctl "hw.opd2404_charge_policy_status")
THERMAL_PRESSURE=$(read_sysctl "hw.opd2404_thermal_pressure")
THERMAL_STATUS=$(read_sysctl "hw.opd2404_thermal_status")
CPUFREQ_STATUS=$(read_sysctl "hw.opd2404_cpufreq_status")
TOUCH_ROTATION=$(read_sysctl "hw.opd2404_touch_rotation")
ROTATE_LOCKED=$(read_default "org.opd2404.rotated" "Locked")
OSK_MODE=$(read_default "org.opd2404.osk" "OskMode")
PLATFORM_UUID=$("$IOREG_BIN" -rd1 -c IOPlatformExpertDevice 2>/dev/null |
    awk -F'"' '$2 == "IOPlatformUUID" && $4 ~ /^[[:xdigit:]-]+$/ { print $4; exit }')
AUTO_SLEEP_DELAY_SEC=$(read_powerd_default "AutoSleepDelaySec")
if [ -z "$AUTO_SLEEP_DELAY_SEC" ]; then
    AUTO_SLEEP_DELAY_SEC=$(read_companion_default "AutoSleepDelaySec")
fi
PERF_PROFILE=$(read_sysctl "hw.opd2404_perf_profile")
if [ -z "$PERF_PROFILE" ]; then
    PERF_PROFILE=$(read_powerd_default "PerfProfile")
fi
if [ -z "$PERF_PROFILE" ]; then
    PERF_PROFILE=$(read_companion_default "PerfProfile")
fi
TOUCH_MODE=$(read_sysctl "hw.opd2404_touch_mode")
if [ -z "$TOUCH_MODE" ]; then
    TOUCH_MODE=$(read_powerd_default "TouchMode")
fi
if [ -z "$TOUCH_MODE" ]; then
    TOUCH_MODE=$(read_companion_default "TouchMode")
fi
TOUCH_WAKE=$(read_sysctl "hw.opd2404_touch_wake")
if [ -z "$TOUCH_WAKE" ]; then
    TOUCH_WAKE=$(read_powerd_default "TouchWakeEnabled")
fi
if [ -z "$TOUCH_WAKE" ]; then
    TOUCH_WAKE=$(read_companion_default "TouchWakeEnabled")
fi
POGO_MAC_MODS=$(read_sysctl "hw.opd2404_pogo_mac_mods")
POGO_PALM_MS=$(read_sysctl "hw.opd2404_pogo_palm_ms")
if [ -z "$POGO_PALM_MS" ]; then
    POGO_PALM_MS=$(read_powerd_default "PogoPalmRejectMs")
fi
if [ -z "$POGO_PALM_MS" ]; then
    POGO_PALM_MS=$(read_companion_default "PogoPalmRejectMs")
fi
TORCH_PCT=$(read_sysctl "hw.opd2404_torch")
NIGHT_SHIFT_K=$(read_sysctl "hw.opd2404_night_shift_kelvin")
CRASHLOG_STATUS=$(read_sysctl "hw.opd2404_crashlog_status")

[ -n "$PEN_STATUS" ] || PEN_STATUS="unavailable"
[ -n "$PANEL_HZ" ] || PANEL_HZ="unavailable"
[ -n "$PANEL_AUTO_MIN_HZ" ] || PANEL_AUTO_MIN_HZ="unavailable"
[ -n "$CHARGE_LIMIT_PCT" ] || CHARGE_LIMIT_PCT="unavailable"
[ -n "$CHARGE_POLICY" ] || CHARGE_POLICY="unavailable"
[ -n "$THERMAL_PRESSURE" ] || THERMAL_PRESSURE="unavailable"
[ -n "$THERMAL_STATUS" ] || THERMAL_STATUS="unavailable"
[ -n "$CPUFREQ_STATUS" ] || CPUFREQ_STATUS="unavailable"
[ -n "$TOUCH_ROTATION" ] || TOUCH_ROTATION="unavailable"
[ -n "$ROTATE_LOCKED" ] || ROTATE_LOCKED="1"
if [ -z "$OSK_MODE" ]; then
    if [ -d "/Library/Input Methods/PadTouchKeyboard.app" ]; then
        OSK_MODE="focus"
    else
        OSK_MODE="always"
    fi
fi
[ -n "$AUTO_SLEEP_DELAY_SEC" ] || AUTO_SLEEP_DELAY_SEC="0"
[ -n "$PERF_PROFILE" ] || PERF_PROFILE="1"
[ -n "$TOUCH_MODE" ] || TOUCH_MODE="0"
[ -n "$TOUCH_WAKE" ] || TOUCH_WAKE="1"
[ -n "$POGO_MAC_MODS" ] || POGO_MAC_MODS="unavailable"
[ -n "$POGO_PALM_MS" ] || POGO_PALM_MS="300"
[ -n "$TORCH_PCT" ] || TORCH_PCT="unavailable"
[ -n "$NIGHT_SHIFT_K" ] || NIGHT_SHIFT_K="unavailable"
[ -n "$CRASHLOG_STATUS" ] || CRASHLOG_STATUS="unavailable"

if [ "$CHECK_MODE" -eq 1 ]; then
    READY_COUNT=0
    TOTAL_COUNT=8

    check_item() {
        label="$1"
        val="$2"
        if [ "$val" != "unavailable" ]; then
            READY_COUNT=$((READY_COUNT + 1))
            printf '[OK]  %-16s %s\n' "$label" "$val"
        else
            printf '[N/A] %-16s unavailable\n' "$label"
        fi
    }

    printf 'OnePlus Pad Pro (OPD2404 / OPD2403) Quick Health Check (read-only)\n'
    check_item "display_hz" "$PANEL_HZ"
    check_item "charge_policy" "$CHARGE_POLICY"
    check_item "thermal" "$THERMAL_STATUS"
    check_item "cpufreq" "$CPUFREQ_STATUS"
    check_item "touch_rotation" "$TOUCH_ROTATION"
    check_item "night_shift" "$NIGHT_SHIFT_K"
    check_item "pen_stylus" "$PEN_STATUS"
    check_item "crashlog" "$CRASHLOG_STATUS"
    printf 'Summary: ready=%d/%d osk_mode=%s rotate_locked=%s\n' \
        "$READY_COUNT" "$TOTAL_COUNT" "$OSK_MODE" "$ROTATE_LOCKED"
elif [ "$JSON_MODE" -eq 1 ]; then
    printf '{'
    printf '"read_only":true,'
    printf '"pen_status":"%s",' "$(json_escape "$PEN_STATUS")"
    printf '"panel_hz":"%s",' "$(json_escape "$PANEL_HZ")"
    printf '"panel_auto_min_hz":"%s",' "$(json_escape "$PANEL_AUTO_MIN_HZ")"
    printf '"charge_limit_pct":"%s",' "$(json_escape "$CHARGE_LIMIT_PCT")"
    printf '"charge_policy_status":"%s",' "$(json_escape "$CHARGE_POLICY")"
    printf '"thermal_pressure":"%s",' "$(json_escape "$THERMAL_PRESSURE")"
    printf '"thermal_status":"%s",' "$(json_escape "$THERMAL_STATUS")"
    printf '"cpufreq_status":"%s",' "$(json_escape "$CPUFREQ_STATUS")"
    printf '"touch_rotation_deg":"%s",' "$(json_escape "$TOUCH_ROTATION")"
    printf '"auto_rotate_locked":"%s",' "$(json_escape "$ROTATE_LOCKED")"
    printf '"osk_mode":"%s",' "$(json_escape "$OSK_MODE")"
    printf '"auto_sleep_delay_sec":"%s",' "$(json_escape "$AUTO_SLEEP_DELAY_SEC")"
    printf '"perf_profile":"%s",' "$(json_escape "$PERF_PROFILE")"
    printf '"touch_mode":"%s",' "$(json_escape "$TOUCH_MODE")"
    printf '"touch_wake":"%s",' "$(json_escape "$TOUCH_WAKE")"
    printf '"pogo_mac_mods":"%s",' "$(json_escape "$POGO_MAC_MODS")"
    printf '"pogo_palm_ms":"%s",' "$(json_escape "$POGO_PALM_MS")"
    printf '"torch_pct":"%s",' "$(json_escape "$TORCH_PCT")"
    printf '"night_shift_kelvin":"%s",' "$(json_escape "$NIGHT_SHIFT_K")"
    printf '"crashlog_status":"%s"' "$(json_escape "$CRASHLOG_STATUS")"
    printf '}\n'
else
    printf 'OnePlus Pad Pro (OPD2404 / OPD2403) Read-Only Hardware Diagnostics\n'
    printf '==================================================================\n'
    printf 'Pen / Stylus:        %s\n' "$PEN_STATUS"
    printf 'Panel Refresh:       %s Hz (auto_min_hz=%s)\n' "$PANEL_HZ" "$PANEL_AUTO_MIN_HZ"
    printf 'Charge Limit:        %s%%\n' "$CHARGE_LIMIT_PCT"
    printf 'Charge Policy:       %s\n' "$CHARGE_POLICY"
    printf 'Thermal Pressure:    %s\n' "$THERMAL_PRESSURE"
    printf 'Thermal Sensors:     %s\n' "$THERMAL_STATUS"
    printf 'CPU Frequency:       %s\n' "$CPUFREQ_STATUS"
    printf 'Touch Rotation:      %s deg (rotate_locked=%s)\n' "$TOUCH_ROTATION" "$ROTATE_LOCKED"
    printf 'OSK Mode:            %s\n' "$OSK_MODE"
    if [ "$AUTO_SLEEP_DELAY_SEC" = "0" ]; then
        printf 'Auto Sleep Delay:    off\n'
    else
        printf 'Auto Sleep Delay:    %s s\n' "$AUTO_SLEEP_DELAY_SEC"
    fi
    case "$PERF_PROFILE" in
        0) printf 'Power Profile:       eco\n' ;;
        2) printf 'Power Profile:       boost\n' ;;
        *) printf 'Power Profile:       balanced\n' ;;
    esac
    if [ "$TOUCH_MODE" = "1" ]; then
        printf 'Touch Mode:          trackpad\n'
    else
        printf 'Touch Mode:          direct\n'
    fi
    printf 'Touch Wake:          %s\n' "$TOUCH_WAKE"
    printf 'Pogo Mac Modifiers:  %s\n' "$POGO_MAC_MODS"
    printf 'Pogo Palm Reject:    %s ms\n' "$POGO_PALM_MS"
    printf 'Rear Torch:          %s%%\n' "$TORCH_PCT"
    printf 'Night Shift:         %s K\n' "$NIGHT_SHIFT_K"
    printf 'Crashlog Blackbox:   %s\n' "$CRASHLOG_STATUS"
fi
