#!/bin/bash

set -eo pipefail
shopt -s lastpipe

# shellcheck source=./zfslib.sh
. "${BASH_SOURCE%/*}/zfslib.sh"
libsh_export_log

#
# definitions
#

POOL_NAME=tmp
POOL_DEVICES=(
	/dev/disk/by-id/nvme-Samsung_SSD_990_PRO_2TB_S7PJNJ0L107220F_1
)
POOL_CREATE_OPTS=(
	"${ZPOOL_CREATE_OPTS[@]}"
	-O compression=zstd-1  # 5231 MiB/s (5143 MiB/s)
	-O checksum=sha256
)

TEST_SIZE=100G
TEST_BS=(4k 16k 64k)
TEST_DATASET_ROOT="${POOL_NAME}/VM2"
TEST_MOUNTPOINT_ROOT="/srv/vm2"
TEST_ZVOL_ROOT="/dev/zvol/${TEST_DATASET_ROOT}"

#
# functions
#

_enforce_4kn() {
	local disk="$1"

	local ss
	ss="$(blockdev --getss "$disk")"
	if (( ss != 4096 )); then
		die "Block device @ ${disk@Q} is not 4Kn (sector size $ss, expected 4096), aborting"
	fi
}

partition_one() {
	local disk="$1"
	local partlabel="$2"

	sgdisk \
		--new=1:0:0 \
		--typecode=1:0700 \
		--change-name=1:"$partlabel" \
		"$disk"
}

format_one_ntfs() {
	local disk="$1"  # unused
	local partlabel="$2"
	local bs="$3"
	local -a opts=( "${@:4}" )

	mkfs.ntfs \
		-Q \
		-c "$(bscalcq -b "$bs")" \
		-L "$partlabel" \
		"${opts[@]}" \
		"/dev/disk/by-partlabel/$partlabel" \
		# EOL
}

with_zvol() {
	local disk="$1"
	shift 1

	local cmd args=()
	cmd="$1"
	args=( "${@:2}" )

	# /dev/zvol symlinks are created asynchronously
	if ! udevadm wait --timeout=10 "$disk"; then
		die "Zvol @ ${disk@Q} does not exist, aborting"
	fi

	# zvol is pre-created, but still trigger and wait on it for uniformity
	udevadm trigger --settle "$disk"

	_enforce_4kn "$disk"

	"$cmd" "$disk" "${args[@]}"
}

with_loopdev() {
	eval "$(ltraps)"

	local path="$1"
	shift 1

	local cmd args=()
	cmd="$1"
	args=( "${@:2}" )

	if ! [[ -f "$path" ]]; then
		die "Loopback image file @ ${path@Q} does not exist, aborting"
	fi

	# Access raw image file via loopback device (this is the only way to enforce 4096-byte LBA)
	local loopdev_path
	loopdev_path="$(
		losetup -Pf --show -b 4096 "$path"
	)"
	ltrap "losetup -d ${loopdev_path@Q}"
	udevadm trigger --settle "$loopdev_path"

	_enforce_4kn "$loopdev_path"

	"$cmd" "$loopdev_path" "${args[@]}"
}

with_qcow2() {
	eval "$(ltraps)"

	local path="$1"
	shift 1

	local cmd args=()
	cmd="$1"
	args=( "${@:2}" )

	if ! [[ -f "$path" ]]; then
		die "Qcow2 image file @ ${path@Q} does not exist, aborting"
	fi

	# Access qcow2 by attaching it to a nbd device
	# NOTE: cannot use `qemu-nbd -c` because it lacks the option to set LBA size; serve and connect separately
	local nbd_path
	nbd_path=/dev/nbd0 # HACK
	local qemu_nbd_pid
	qemu-nbd \
		-k "$path.sock" \
		--discard=unmap \
		--detect-zeroes=unmap \
		"$path" & qemu_nbd_pid=$!
	ltrap "kill $qemu_nbd_pid && wait $qemu_nbd_pid"
	sleep 0.1 # HACK
	nbd-client -unix "$path.sock" "$nbd_path" -b 4096
	ltrap "nbd-client -d ${nbd_path@Q}"
	udevadm trigger --settle "$nbd_path"

	_enforce_4kn "$nbd_path"

	"$cmd" "$nbd_path" "${args[@]}"
}

#
# main
#

eval "$(globaltraps)"
set -x

zpool destroy "${POOL_NAME}" ||:
blkdiscard -v -f "${POOL_DEVICES[@]}"
zpool create \
	"${POOL_CREATE_OPTS[@]}" \
	"${POOL_NAME}" -m "/mnt/zfs/${POOL_NAME}" -O canmount=off \
	"${POOL_DEVICES[@]}" \
	# EOL

zfs_allow_create "${POOL_NAME}" intelfx

zfs create -p \
	-o mountpoint="${TEST_MOUNTPOINT_ROOT}" \
	"${TEST_DATASET_ROOT}"

par1 zfs create -p \
	::: "${TEST_DATASET_ROOT}"/{img,qcow2,vol}

# Create test images
for bs in "${TEST_BS[@]}"; do
	# enclosing recordsize must be aligned with qcow2 _subcluster_ size, of which there are 32 per cluster
	QCOW2_CLUSTER_SIZE="$(bscalcq -k "${bs} * 32")k"

	par1 zfs create -p \
		-o recordsize="${bs}" \
		::: "${TEST_DATASET_ROOT}"/{img,qcow2}/"test-${bs}"
	zfs create -p \
		-V "${TEST_SIZE}" \
		-o volblocksectorsize=4096 \
		-o volblocksize="${bs}" \
		"${TEST_DATASET_ROOT}/vol/test-${bs}"
	truncate -s "${TEST_SIZE}" \
		"${TEST_MOUNTPOINT_ROOT}/img/test-${bs}/file.img"
	qemu-img create -f qcow2 -o preallocation=off,extended_l2=on,cluster_size="${QCOW2_CLUSTER_SIZE}" \
		"${TEST_MOUNTPOINT_ROOT}/qcow2/test-${bs}/file.qcow2" "${TEST_SIZE}"
done
zfs snapshot -r "${TEST_DATASET_ROOT}@0"

# Partition test images
for bs in "${TEST_BS[@]}"; do
	ZVOL_PATH="${TEST_ZVOL_ROOT}/vol/test-${bs}"
	IMG_PATH="${TEST_MOUNTPOINT_ROOT}/img/test-${bs}/file.img"
	QCOW2_PATH="${TEST_MOUNTPOINT_ROOT}/qcow2/test-${bs}/file.qcow2"

	with_zvol \
		"${ZVOL_PATH}" \
		partition_one "test-vol-${bs}"

	with_loopdev \
		"${IMG_PATH}" \
		partition_one "test-img-${bs}"

	with_qcow2 \
		"${QCOW2_PATH}" \
		partition_one "test-qcow2-${bs}"
done
zfs snapshot -r "${TEST_DATASET_ROOT}@0part"

# Format test images
for bs in "${TEST_BS[@]}"; do
	ZVOL_PATH="${TEST_ZVOL_ROOT}/vol/test-${bs}"
	IMG_PATH="${TEST_MOUNTPOINT_ROOT}/img/test-${bs}/file.img"
	QCOW2_PATH="${TEST_MOUNTPOINT_ROOT}/qcow2/test-${bs}/file.qcow2"

	with_zvol \
		"${ZVOL_PATH}" \
		format_one_ntfs "test-vol-${bs}" "${bs}"

	with_loopdev \
		"${IMG_PATH}" \
		format_one_ntfs "test-img-${bs}" "${bs}"

	with_qcow2 \
		"${QCOW2_PATH}" \
		format_one_ntfs "test-qcow2-${bs}" "${bs}"
done
zfs snapshot -r "${TEST_DATASET_ROOT}@fs"
