#!/usr/bin/env bash
# Configure Linux /dev/i2c-* permissions so non-root desktop users can control
# external monitors via DDC/CI without running as root.
set -euo pipefail

export PATH="${PATH}:/usr/sbin:/sbin"

UDEV_RULE_NAME="65-monitor-tray-i2c.rules"
UDEV_RULE_PATH="/etc/udev/rules.d/${UDEV_RULE_NAME}"
MODULES_CONF_PATH="/etc/modules-load.d/i2c-dev.conf"

ALL_I2C=0
TARGET_USER=""

usage() {
    cat <<EOF
Usage: sudo "$0" [OPTIONS] [USERNAME]

Configure Linux /dev/i2c-* permissions for non-root DDC/CI monitor control.

Options:
  --all-i2c   Grant access to all /dev/i2c-* buses instead of scoping to PCI
              display controllers (ATTRS{class}=="0x03*"). Use on ARM/SoC or
              non-PCI display adapters if monitors are not detected.
  -h, --help  Show this help message and exit.

Arguments:
  USERNAME    Target non-root user to add to the 'i2c' group (auto-detected
              from SUDO_USER, DOAS_USER, or PKEXEC_UID when omitted).
EOF
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --all-i2c)
            ALL_I2C=1
            shift
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        --)
            shift
            break
            ;;
        -*)
            echo "Unknown option: $1" >&2
            usage >&2
            exit 2
            ;;
        *)
            if [[ -n "${TARGET_USER}" ]]; then
                echo "Unexpected extra argument: $1" >&2
                usage >&2
                exit 2
            fi
            TARGET_USER="$1"
            shift
            ;;
    esac
done

if [[ $# -gt 0 ]]; then
    if [[ -n "${TARGET_USER}" || $# -gt 1 ]]; then
        echo "Unexpected extra arguments: $*" >&2
        usage >&2
        exit 2
    fi
    TARGET_USER="$1"
fi

if [[ "${EUID}" -ne 0 ]]; then
    printf 'Please run this script as root, e.g.: sudo "%s"\n' "$0" >&2
    exit 1
fi

if [[ -z "${TARGET_USER}" ]]; then
    if [[ -n "${SUDO_USER:-}" && "${SUDO_USER}" != "root" ]]; then
        TARGET_USER="${SUDO_USER}"
    elif [[ -n "${DOAS_USER:-}" && "${DOAS_USER}" != "root" ]]; then
        TARGET_USER="${DOAS_USER}"
    elif [[ -n "${PKEXEC_UID:-}" && "${PKEXEC_UID}" != "0" ]]; then
        TARGET_USER="$(id -nu "${PKEXEC_UID}" 2>/dev/null || true)"
    elif [[ -n "${USER:-}" && "${USER}" != "root" ]]; then
        TARGET_USER="${USER}"
    fi
fi

if [[ -z "${TARGET_USER}" || "${TARGET_USER}" == "root" ]]; then
    printf 'Could not determine non-root target user. Run via: sudo "%s" [USERNAME]\n' "$0" >&2
    exit 1
fi

if ! id "${TARGET_USER}" >/dev/null 2>&1; then
    echo "Target user '${TARGET_USER}' does not exist." >&2
    exit 1
fi

TMP_DIR="$(mktemp -d)"
trap 'rm -rf "${TMP_DIR}"' EXIT

echo "==> Ensuring i2c-dev kernel module is available..."
if [[ -d /sys/class/i2c-dev ]]; then
    echo "    i2c-dev is already loaded or built into the kernel."
elif command -v modprobe >/dev/null 2>&1; then
    modprobe i2c-dev
else
    echo "Error: /sys/class/i2c-dev is absent and 'modprobe' was not found." >&2
    echo "Install 'kmod' or verify your kernel supports i2c-dev." >&2
    exit 1
fi

printf 'i2c-dev\n' > "${TMP_DIR}/i2c-dev.conf"
install -D -m 0644 "${TMP_DIR}/i2c-dev.conf" "${MODULES_CONF_PATH}"

echo "==> Ensuring 'i2c' group exists and adding user '${TARGET_USER}'..."
if ! getent group i2c >/dev/null 2>&1; then
    groupadd --system i2c
elif [[ -r /etc/group ]] && ! grep -q '^i2c:' /etc/group; then
    # Fedora Atomic/Silverblue (nss-altfiles): mirror /usr/lib/group entry so usermod succeeds.
    getent group i2c >> /etc/group
fi
usermod -aG i2c "${TARGET_USER}"

echo "==> Installing udev rule (${UDEV_RULE_PATH})..."
if [[ "${ALL_I2C}" -eq 1 ]]; then
    cat <<'EOF' > "${TMP_DIR}/${UDEV_RULE_NAME}"
# Grant active desktop seat users (uaccess) and 'i2c' group members read/write
# access to all /dev/i2c-* buses (configured via --all-i2c).
SUBSYSTEM=="i2c-dev", KERNEL=="i2c-[0-9]*", GROUP="i2c", MODE="0660", TAG+="uaccess"
EOF
else
    cat <<'EOF' > "${TMP_DIR}/${UDEV_RULE_NAME}"
# Grant active desktop seat users (uaccess) and 'i2c' group members read/write
# access to PCI display controller DDC/CI buses (avoids exposing SMBus/RAM SPD).
SUBSYSTEM=="i2c-dev", KERNEL=="i2c-[0-9]*", ATTRS{class}=="0x03*", GROUP="i2c", MODE="0660", TAG+="uaccess"
EOF
fi
install -D -m 0644 "${TMP_DIR}/${UDEV_RULE_NAME}" "${UDEV_RULE_PATH}"

echo "==> Reloading udev rules..."
if command -v udevadm >/dev/null 2>&1; then
    udevadm control --reload-rules
    udevadm trigger --action=add --subsystem-match=i2c-dev || udevadm trigger --subsystem-match=i2c-dev
    udevadm settle || true
else
    echo "Warning: 'udevadm' not found; reboot or reload udev rules manually." >&2
fi

echo ""
echo "Done! On systemd desktop sessions, uaccess grants immediate access to display I2C buses."
echo "Log out and log back in (or reboot) for '${TARGET_USER}' to pick up 'i2c' group membership everywhere."
echo "Verify with: monitor-tray --diagnose (or .venv/bin/monitor-tray --diagnose)"
