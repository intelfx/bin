#!/bin/bash

set -eo pipefail
shopt -s lastpipe
# shellcheck source=../lib/lib.sh
. lib.sh

_usage() {
	cat <<EOF
Usage: $0 [--by FIELD] [--as NAME] [--label LABEL] [DISK...]

Format each DISK as a LUKS2 volume with sane defaults and a reasonable choice
of keyslots, and register it in /etc/crypttab.

The LUKS2 volume is created with 4k sectors, 512-bit AES-XTS key, and persistent
volume flags to --allow-discards and --perf-no_{read,write}_workqueue.

For each DISK, the the following keyslots are added:
  - a 64-byte random keyfile at /etc/cryptsetup-keys.d/NAME.key;
  - a user passphrase;
  - a TPM2 token using PCRs 0+2+5+7.

Arguments:
	DISK
		Name of the disk to format, resolved to a block device via the
		selected FIELD (by default, /dev/disk/by-partlabel/DISK).
		Also used as the default dm-crypt mapping name and LUKS2 label.

Options:
	--by FIELD
		Name of udev block device property used to look up DISK
		via /dev/disk/by-FIELD/ (default: partlabel).

	--as NAME
		Use NAME instead of DISK as the mapping name and keyfile name.
		Only valid with a single DISK.

	--label LABEL
		Use LABEL instead of NAME (or DISK) as the LUKS volume label.
		Only valid with a single DISK.

	-h, --help
		Show this help.
EOF
}


#
# args
#

declare -A _args=(
	[-h\|--help]=ARG_USAGE
	[--by:]='ARG_DISK_FIELD default=partlabel'
	[--as:]='ARG_DISK_NAME'
	[--label:]='ARG_DISK_LABEL'
	[--initrd]='ARG_INITRD'
	[--]=ARGS
)
parse_args _args "$@" || usage
[[ ! $ARG_USAGE ]] || usage

if [[ ${ARG_DISK_NAME+set} ]] && (( ${#ARGS[@]} > 1 )); then
	die "--as NAME makes no sense when more than one disk is specified"
fi
if [[ ${ARG_DISK_LABEL+set} ]] && (( ${#ARGS[@]} > 1 )); then
	die "--label LABEL makes no sense when more than one disk is specified"
fi

#
# main
#

luks_defs() {
	name="$1"
	disk="/dev/disk/by-${ARG_DISK_FIELD:-partlabel}/$name"
	mapping="${ARG_DISK_NAME:-$name}"
	keyfile="/etc/cryptsetup-keys.d/$mapping.key"
	luksformat_args=(
		--type luks2
		--sector-size 4096
		--key-size 512
		--label "${label:-$mapping}"
		--batch-mode
	)
	luksopen_args=(
		--allow-discards
		--perf-no_{read,write}_workqueue
		--persistent
	)
	luks_empty_args=(
		--key-file "$EMPTY_FILE"  # `cryptsetup --key-file` does not accept /dev/null
	)
	luks_kdf_keyfile_args=(
		--pbkdf pbkdf2
		--pbkdf-force-iterations 1000
	)
	luks_kdf_passphrase_args=(
		--pbkdf argon2id
		--pbkdf-force-iterations 9
		--pbkdf-memory $((1024*1024))  # kilobytes
	)

	cryptenroll_empty_args=(
		--unlock-empty
		--wipe-slot=empty
	)
	cryptenroll_headless_args=(
		# FIXME: `systemd-cryptenroll --unlock-headless` does not consider auto-keyfile (why is it even there, then?)
		# --unlock-headless
		--unlock-key-file="/etc/cryptsetup-keys.d/$mapping.key"
	)
	cryptenroll_kdf_keyfile_args=(
		--pbkdf-type=minimal
	)
	cryptenroll_kdf_passphrase_args=(
		--pbkdf-type=argon2id
		--pbkdf-force-iterations=9
		--pbkdf-memory-cost=$((1024*1024*1024))  # bytes
	)
	cryptenroll_add_passphrase_args=(
		"${cryptenroll_kdf_passphrase_args[@]}"
		--password
	)
	cryptenroll_add_keyfile_args=(
		# `systemd-cryptenroll --auto-keyfile` already enforces a minimal KDF
		# "${cryptenroll_kdf_keyfile_args[@]}"
		--auto-keyfile="$mapping"
	)
	cryptenroll_add_tpm_args=(
		--wipe-slot=tpm2
		--tpm2-pcrs=0+2+5+7
	)
}

luks_format() {
	eval "$(ltraps)"

	luks_defs "$@"

	if ! [[ -b "$disk" ]]; then
		err "luks($name): $disk does not exist"
		return 1
	fi

	# format with a temporary empty passphrase
	_trace cryptsetup luksFormat --batch-mode "${luksformat_args[@]}" "${luks_kdf_keyfile_args[@]}" "${luks_empty_args[@]}" "$disk" || return
	# open/close to set persistent parameters
	_trace cryptsetup luksOpen "${luksopen_args[@]}" "${luks_empty_args[@]}" "$disk" "$mapping" || return
	_trace cryptsetup luksClose "$mapping" || return

	# add passphrase, keyfile, tpm2 via cryptenroll, remove empty passphrase
	_trace systemd-cryptenroll "${cryptenroll_empty_args[@]}" "${cryptenroll_add_keyfile_args[@]}" "$disk" || return
	_trace systemd-cryptenroll "${cryptenroll_headless_args[@]}" "${cryptenroll_add_passphrase_args[@]}" "$disk" || return
	_trace systemd-cryptenroll "${cryptenroll_headless_args[@]}" "${cryptenroll_add_tpm_args[@]}" "$disk" || return

	uuid="$(blkid "$disk" -s UUID -o value)"

	local crypttab_options="none"
	if [[ $ARG_INITRD ]]; then
		crypttab_options="x-initrd.attach,tpm2-device=auto"
	fi

	printf "%s\t%s\t%s\n" \
		"$mapping" \
		"$disk" \
		"$crypttab_options" \
	>>/etc/crypttab
}

rc=0
changed=0
eval "$(globaltraps)"

EMPTY_FILE="$(mktemp1)"
ltrap "rm -f ${EMPTY_FILE@Q}"

for arg in "${ARGS[@]}"; do
	luks_format "$arg" && changed=1 || rc=$?
done

if (( changed )); then
	_trace systemctl daemon-reload
	_trace systemctl restart -v cryptsetup.target

exit "$rc"
