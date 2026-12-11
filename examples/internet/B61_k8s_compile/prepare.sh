#!/usr/bin/env bash
# Prepare an Ubuntu host for the B61 native KVM/K3s workflow. Install missing
# packages and put B61's kubectl under ~/.local/share/seedemu/bin.
#
# Default role:
#   control     The machine runs K8sTools.py and also acts as a KVM hypervisor.
#               It needs kubectl, ansible-playbook, Docker, and KVM/libvirt.
#
# Optional role:
#   hypervisor  A remote KVM hypervisor controlled over SSH. It does not need
#               kubectl or ansible-playbook, but the current multi-host scripts
#               do require Python/PyYAML, Docker, SSH, rsync, KVM, and libvirt.
#
# kubectl version:
#   All B61 macvlan+VLAN configs and the current B62/B63 configs use K3s
#   v1.29.15+k3s1, so this script installs kubectl v1.29.15 by default.
#
# Common invocations:
#
#   ./prepare.sh
#   ./prepare.sh --role hypervisor
#   ./prepare.sh --verify-only
#
# Run this script as the normal account that will run the SeedEMU workflow.
# The script calls sudo for system changes. Do not run the whole script with
# sudo, because it must configure groups, SSH keys, and Docker access for the
# normal account.
#
# Multi-host requirements outside package installation:
#   - Run the default control role on the control/local-hypervisor machine.
#   - Run --role hypervisor on every remote KVM hypervisor.
#   - Copy the control machine's SSH public key to each remote hypervisor.
#   - Confirm key-based SSH and `sudo -n true` work on every hypervisor.
#   - Every hypervisor needs hardware virtualization (/dev/kvm), enough
#     CPU/RAM/disk, and network/firewall access for the configured K3s/VXLAN
#     traffic.
set -euo pipefail

ROLE="control"
KUBECTL_VERSION="${KUBECTL_VERSION:-v1.29.15}"
VERIFY_ONLY="false"
CONFIGURE_PASSWORDLESS_SUDO="${SEED_CONFIGURE_PASSWORDLESS_SUDO:-true}"

usage() {
    cat <<'EOF'
Usage: ./prepare.sh [options]

Options:
  --role control|hypervisor   Host role. Default: control.
  --kubectl-version VERSION   Exact kubectl version for the control role.
                              Default: v1.29.15.
  --verify-only               Do not install or modify; only verify.
  -h, --help                  Show this help.

Environment:
  KUBECTL_VERSION                    Alternative exact kubectl version.
  SEED_CONFIGURE_PASSWORDLESS_SUDO   true (default) or false.
EOF
}

die() {
    echo "ERROR: $*" >&2
    exit 1
}

while [ "$#" -gt 0 ]; do
    case "$1" in
        --role)
            [ "$#" -ge 2 ] || die "--role requires a value"
            ROLE="$2"
            shift 2
            ;;
        --kubectl-version)
            [ "$#" -ge 2 ] || die "--kubectl-version requires a value"
            KUBECTL_VERSION="$2"
            shift 2
            ;;
        --verify-only)
            VERIFY_ONLY="true"
            shift
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            die "unknown argument: $1"
            ;;
    esac
done

case "${ROLE}" in
    control|hypervisor) ;;
    *) die "--role must be control or hypervisor" ;;
esac

[[ "${KUBECTL_VERSION}" =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ ]] ||
    die "kubectl version must look like v1.29.15: ${KUBECTL_VERSION}"

if [ "${EUID}" -eq 0 ]; then
    die "run this script as the normal SeedEMU user, without sudo"
fi

TARGET_USER="$(id -un)"
TARGET_HOME="$(getent passwd "${TARGET_USER}" | cut -d: -f6)"
[ -n "${TARGET_HOME}" ] || die "cannot determine home directory for ${TARGET_USER}"
KUBECTL_DIR="${TARGET_HOME}/.local/share/seedemu/bin"
export PATH="${KUBECTL_DIR}:${TARGET_HOME}/.local/bin:${PATH}"

requireCommand() {
    command -v "$1" >/dev/null 2>&1 || die "missing command: $1"
}

# Return whether $1=package is installed and configured, including held packages.
isPackageInstalled() {
    [ "$(dpkg-query -W -f='${db:Status-Status}' "$1" 2>/dev/null)" = "installed" ]
}

# Install only missing packages for ROLE, including Buildx when Docker lacks it.
installPackages() {
    command -v apt-get >/dev/null 2>&1 || die "this script currently supports apt-based Ubuntu/Debian hosts"
    command -v docker >/dev/null 2>&1 || die "Docker is not installed; install Docker before running this script"

    local -a required=(
        acl python3-yaml qemu-utils libvirt-daemon-system libvirt-clients
        virtinst openssh-client openssh-server rsync curl ca-certificates iproute2
    )
    local qemu_package package missing_buildx=false
    local -a missing=()
    case "$(dpkg --print-architecture)" in
        amd64|i386) qemu_package=qemu-system-x86 ;;
        arm64|armhf) qemu_package=qemu-system-arm ;;
        *) die "unsupported architecture for KVM: $(dpkg --print-architecture)" ;;
    esac
    required+=("${qemu_package}")

    if [ "${ROLE}" = "control" ]; then
        required+=(ansible-core)
    fi
    for package in "${required[@]}"; do
        if ! isPackageInstalled "${package}"; then
            missing+=("${package}")
        fi
    done
    if ! docker buildx version >/dev/null 2>&1; then
        missing_buildx=true
    fi
    if [ "${#missing[@]}" -eq 0 ] && [ "${missing_buildx}" = "false" ]; then
        echo ">> Required packages and Docker Buildx are already installed; skipping APT"
        return
    fi

    sudo apt-get check || die "APT has broken dependencies and is needed to install missing host tools. Review 'sudo apt-get -s --fix-broken install' before retrying"
    sudo apt-get update
    if [ "${missing_buildx}" = "true" ]; then
        if apt-cache show docker-buildx-plugin >/dev/null 2>&1; then
            missing+=(docker-buildx-plugin)
        elif apt-cache show docker-buildx >/dev/null 2>&1; then
            missing+=(docker-buildx)
        else
            die "neither docker-buildx-plugin nor docker-buildx is available from the configured APT sources"
        fi
    fi
    echo ">> Installing missing packages: ${missing[*]}"
    sudo DEBIAN_FRONTEND=noninteractive apt-get install -y "${missing[@]}"
}

kubectlArchitecture() {
    case "$(uname -m)" in
        x86_64|amd64) printf '%s\n' amd64 ;;
        aarch64|arm64) printf '%s\n' arm64 ;;
        *) die "unsupported kubectl architecture: $(uname -m)" ;;
    esac
}

# Install KUBECTL_VERSION in KUBECTL_DIR and leave other kubectl copies alone.
installKubectl() (
    local architecture temporary_dir checksum
    if [ -x "${KUBECTL_DIR}/kubectl" ] && verifyKubectlVersion "${KUBECTL_DIR}/kubectl"; then
        echo ">> Reusing kubectl from ${KUBECTL_DIR}"
        return
    fi

    architecture="$(kubectlArchitecture)"
    temporary_dir="$(mktemp -d)"
    trap 'rm -rf "${temporary_dir:-}"' EXIT

    echo ">> Installing exact kubectl version ${KUBECTL_VERSION} (${architecture})"
    curl -fL --retry 5 --retry-delay 3 \
        -o "${temporary_dir}/kubectl" \
        "https://dl.k8s.io/release/${KUBECTL_VERSION}/bin/linux/${architecture}/kubectl"
    curl -fL --retry 5 --retry-delay 3 \
        -o "${temporary_dir}/kubectl.sha256" \
        "https://dl.k8s.io/release/${KUBECTL_VERSION}/bin/linux/${architecture}/kubectl.sha256"

    checksum="$(cat "${temporary_dir}/kubectl.sha256")"
    printf '%s  %s\n' "${checksum}" "${temporary_dir}/kubectl" | sha256sum --check
    install -d -m 0755 "${KUBECTL_DIR}"
    install -m 0755 "${temporary_dir}/kubectl" "${KUBECTL_DIR}/kubectl"
)

# Enable required services and add missing groups for TARGET_USER.
enableServicesAndPermissions() {
    local service group configured_groups
    for service in libvirtd ssh docker; do
        if [ "${service}" = "ssh" ] && systemctl is-enabled --quiet ssh.socket && systemctl is-active --quiet ssh.socket; then
            continue
        fi
        if ! systemctl is-enabled --quiet "${service}" || ! systemctl is-active --quiet "${service}"; then
            echo ">> Enabling ${service}"
            sudo systemctl enable --now "${service}"
        fi
    done

    configured_groups=" $(id -nG "${TARGET_USER}") "
    for group in libvirt kvm docker; do
        getent group "${group}" >/dev/null 2>&1 || die "required group does not exist: ${group}"
        if [[ "${configured_groups}" != *" ${group} "* ]]; then
            echo ">> Adding ${TARGET_USER} to the ${group} group"
            sudo usermod -aG "${group}" "${TARGET_USER}"
        fi
    done
}

configurePasswordlessSudo() {
    if [ "${CONFIGURE_PASSWORDLESS_SUDO}" != "true" ]; then
        echo ">> Skipping passwordless sudo configuration"
        return
    fi
    if sudo -kn -- bash -c ':' >/dev/null 2>&1; then
        echo ">> Passwordless sudo is already available"
        return
    fi

    local safe_user sudoers_path
    safe_user="${TARGET_USER//[^A-Za-z0-9_.-]/_}"
    sudoers_path="/etc/sudoers.d/90-seedemu-k8s-${safe_user}"
    echo ">> Configuring passwordless sudo required by the multi-host scripts"
    printf '%s ALL=(ALL) NOPASSWD:ALL\n' "${TARGET_USER}" | sudo tee "${sudoers_path}" >/dev/null
    sudo chmod 0440 "${sudoers_path}"
    sudo visudo -cf "${sudoers_path}"
}

ensureSshKey() {
    local ssh_dir ssh_key
    ssh_dir="${TARGET_HOME}/.ssh"
    ssh_key="${ssh_dir}/id_ed25519"

    if [ -f "${ssh_key}" ]; then
        echo ">> Reusing SSH key ${ssh_key}"
        if [ ! -f "${ssh_key}.pub" ]; then
            ssh-keygen -y -f "${ssh_key}" > "${ssh_key}.pub"
            chmod 0644 "${ssh_key}.pub"
        fi
        return
    fi

    echo ">> Creating SSH key ${ssh_key}"
    install -d -m 0700 "${ssh_dir}"
    ssh-keygen -t ed25519 -f "${ssh_key}" -N "" -C "seedemu-k8s"
    chmod 0600 "${ssh_key}"
    chmod 0644 "${ssh_key}.pub"
}

# Check $1=kubectl command against KUBECTL_VERSION.
verifyKubectlVersion() {
    "$1" version --client --output=json | python3 -c '
import json
import sys

expected = sys.argv[1]
actual = json.load(sys.stdin)["clientVersion"]["gitVersion"]
if actual != expected:
    raise SystemExit(f"kubectl version mismatch: actual={actual}, expected={expected}")
print(f"kubectl version: OK ({actual})")
' "${KUBECTL_VERSION}"
}

verifyHost() {
    echo ">> Verifying role=${ROLE}"

    local command_name
    for command_name in \
        python3 curl docker ssh scp ssh-keygen rsync ip bridge \
        virsh virt-install qemu-img getfacl setfacl systemctl; do
        requireCommand "${command_name}"
    done

    python3 -c 'import yaml; print("PyYAML: OK")'
    test -c /dev/kvm || die "/dev/kvm is missing; enable hardware virtualization or KVM passthrough"

    systemctl is-active --quiet libvirtd || die "libvirtd is not active"
    systemctl is-active --quiet ssh || systemctl is-active --quiet ssh.socket || die "neither SSH service nor SSH socket is active"
    systemctl is-active --quiet docker || die "Docker service is not active"

    qemu-img --version
    virt-install --version
    ip -Version
    bridge -Version

    if [ "${CONFIGURE_PASSWORDLESS_SUDO}" = "true" ] && ! sudo -n true >/dev/null 2>&1; then
        die "passwordless sudo was requested, but sudo -n still fails"
    fi

    if [ "${ROLE}" = "control" ]; then
        requireCommand ansible-playbook
        requireCommand kubectl
        ansible-playbook --version
        verifyKubectlVersion kubectl
    fi

    # sudo verifies the daemons immediately. The unprivileged checks below
    # require a new login when group membership was added by this run.
    sudo virsh -c qemu:///system list --all >/dev/null
    sudo docker info >/dev/null
    docker buildx version

    local active_groups missing_groups=""
    active_groups=" $(id -nG) "
    for command_name in libvirt kvm docker; do
        case "${active_groups}" in
            *" ${command_name} "*) ;;
            *) missing_groups="${missing_groups} ${command_name}" ;;
        esac
    done

    if [ -n "${missing_groups}" ]; then
        echo
        echo "Installation completed, but this login session does not yet have these groups:${missing_groups}"
        echo "Log out and log in again, then run:"
        echo "  ./prepare.sh --role ${ROLE} --kubectl-version ${KUBECTL_VERSION} --verify-only"
        return
    fi

    virsh -c qemu:///system list --all >/dev/null
    docker info >/dev/null
    test -r /dev/kvm && test -w /dev/kvm || die "${TARGET_USER} cannot read/write /dev/kvm"

    echo
    echo "SeedEMU B61 ${ROLE} host verification: PASS"
}

main() {
    if [ "${VERIFY_ONLY}" = "false" ]; then
        sudo -v
        installPackages
        if [ "${ROLE}" = "control" ]; then
            installKubectl
        fi
        enableServicesAndPermissions
        configurePasswordlessSudo
        if [ "${ROLE}" = "control" ]; then
            ensureSshKey
        fi
    fi

    verifyHost
}

main "$@"
