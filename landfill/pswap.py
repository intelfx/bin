#!/usr/bin/env python3
"""Swap the memory of one or more processes out, or back in. Needs root.

"out" has two independent steps:

  1. Pages mapped exactly once: process_madvise(MADV_PAGEOUT) on each VMA.
     The kernel skips every page that has more than one mapping.
  2. Pages mapped several times, but only by the given PIDs: found by comparing
     /proc/PID/pagemap with /proc/kpagecount, then paged out through DAMON.

Shared mappings of an object that is also mapped by a process outside the given
set are skipped in both steps. See vma_wanted() for the exact policy.

"in" reads swapped-out pages back. Private pages are also mapped again, whereas
shmem pages are only brought back into RAM.
"""

import argparse
import ctypes
import os
import re
import struct
import sys
import time
from collections import Counter

# --- Constants ---------------------------------------------------------------

PAGE = os.sysconf('SC_PAGE_SIZE')

NR_process_madvise = 440  # same number on all architectures except alpha
MADV_WILLNEED, MADV_PAGEOUT = 3, 21
MADVISE_CHUNK = 1 << 30  # stay below MAX_RW_COUNT

# /proc/PID/pagemap entries
PM_PRESENT = 1 << 63
PM_SWAP = 1 << 62
PM_FILE = 1 << 61  # file-backed page or shmem
PM_PFN = (1 << 55) - 1

# /proc/kpageflags entries
KPF_COMPOUND_HEAD = 1 << 15
KPF_COMPOUND_TAIL = 1 << 16

DAMON = '/sys/kernel/mm/damon/admin/kdamonds'
DAMON_SAMPLE_US = 5_000
DAMON_AGGR_US = 20_000  # the page-out scheme is applied once per interval
DAMON_ROUND_SEC = 0.5  # maximum run time before we rescan the PIDs
DAMON_IDLE_POLLS = 3  # end a round early after this many idle polls
DAMON_MAX_RANGES = 1000  # physical ranges per DAMON run


def warn(msg):
	print(f'pswap: {msg}', file=sys.stderr)


# --- Reading /proc -----------------------------------------------------------


def vmas(pid):
	"""Yield one dict per VMA: our own lowercase keys plus the smaps fields.

	The smaps sizes are strings in KiB; VmFlags is a list.
	"""
	header = re.compile(r'([0-9a-f]+)-([0-9a-f]+) (\S+) ([0-9a-f]+) (\S+) (\d+)')
	cur = None
	with open(f'/proc/{pid}/smaps') as f:
		for line in f:
			m = header.match(line)
			if m:
				if cur:
					yield cur
				cur = {
					'start': int(m[1], 16),
					'end': int(m[2], 16),
					'offset': int(m[4], 16),
					'object': (m[5], int(m[6])),
				}
			else:
				key, value = line.split(':', 1)
				cur[key] = value.split() if key == 'VmFlags' else value.split()[0]
	if cur:
		yield cur


def pagemap(pid, vma):
	"""Yield (address, pagemap entry) for each page of a VMA."""
	with open(f'/proc/{pid}/pagemap', 'rb', 0) as f:
		for start in range(vma['start'], vma['end'], 512 * PAGE):
			count = min(512, (vma['end'] - start) // PAGE)
			data = os.pread(f.fileno(), count * 8, start // PAGE * 8)
			for i, (entry,) in enumerate(struct.iter_unpack('Q', data)):
				yield start + i * PAGE, entry


def read_u64(f, index):
	"""Read one entry of /proc/kpagecount or /proc/kpageflags (0 if none)."""
	data = os.pread(f.fileno(), 8, index * 8)
	return struct.unpack('Q', data)[0] if len(data) == 8 else 0


def objects_mapped_outside(pids):
	"""Return (device, inode) of everything mapped by processes not in pids."""
	found = set()
	for pid in filter(str.isdigit, os.listdir('/proc')):
		if int(pid) in pids:
			continue
		try:
			with open(f'/proc/{pid}/maps') as f:
				for line in f:
					device, inode = line.split(None, 5)[3:5]
					if inode != '0':
						found.add((device, int(inode)))
		except OSError:
			pass  # the process has exited
	return found


# --- Policy: what to page out ------------------------------------------------


def is_shared(vma):
	return 'sh' in vma['VmFlags']


def vma_wanted(vma, outside):
	"""Decide whether a VMA is considered for page-out at all."""
	if {'lo', 'pf', 'ht'} & set(vma['VmFlags']):
		return False  # locked, PFN-mapped, hugetlb: not reclaimable
	if is_shared(vma):
		return int(vma['Rss']) > 0 and vma['object'] not in outside
	return int(vma['Anonymous']) > 0


def page_wanted(vma, entry):
	"""Decide whether a page of a wanted VMA is a candidate for step 2."""
	if not entry & PM_PRESENT:
		return False
	# In private mappings, take anonymous pages only (not e.g. library text).
	return is_shared(vma) or not entry & PM_FILE


# --- Step 1: pages mapped exactly once ---------------------------------------

libc = ctypes.CDLL(None, use_errno=True)


class iovec(ctypes.Structure):
	_fields_ = [('base', ctypes.c_void_p), ('len', ctypes.c_size_t)]


def advise(pidfd, vma, advice):
	"""Call process_madvise() for a whole VMA; warn and give up on error."""
	for start in range(vma['start'], vma['end'], MADVISE_CHUNK):
		iov = iovec(start, min(MADVISE_CHUNK, vma['end'] - start))
		ret = libc.syscall(
			ctypes.c_long(NR_process_madvise),
			ctypes.c_int(pidfd),
			ctypes.byref(iov),
			ctypes.c_ulong(1),
			ctypes.c_int(advice),
			ctypes.c_uint(0),
		)
		if ret < 0:
			err = os.strerror(ctypes.get_errno())
			warn(f'skipping {vma["start"]:x}-{vma["end"]:x}: {err}')
			return


def page_out_exclusive(pids, outside):
	for pid in pids:
		pidfd = os.pidfd_open(pid)
		for vma in vmas(pid):
			if vma_wanted(vma, outside):
				advise(pidfd, vma, MADV_PAGEOUT)
		os.close(pidfd)


# --- Step 2: pages mapped several times, but only within the set -------------


def folio_pfns(kpageflags, pfn):
	"""Return the range of PFNs in the same folio as pfn."""
	flags = read_u64(kpageflags, pfn)
	if not flags & (KPF_COMPOUND_HEAD | KPF_COMPOUND_TAIL):
		return range(pfn, pfn + 1)
	first = pfn
	while read_u64(kpageflags, first) & KPF_COMPOUND_TAIL:
		first -= 1
	end = first + 1
	while read_u64(kpageflags, end) & KPF_COMPOUND_TAIL:
		end += 1
	return range(first, end)


def find_set_only_pfns(pids, outside):
	"""Return sorted PFNs that have several mappings, all of them in pids.

	DAMON pages out whole folios. Therefore a folio is taken only if this holds
	for all of its pages (with at least one page mapped more than once).
	"""
	ours = Counter()  # PFN -> number of mappings seen in our PIDs
	for pid in pids:
		for vma in vmas(pid):
			if vma_wanted(vma, outside):
				ours.update(
					entry & PM_PFN
					for _, entry in pagemap(pid, vma)
					if page_wanted(vma, entry)
				)

	result, seen = [], set()
	with (
		open('/proc/kpagecount', 'rb', 0) as kpagecount,
		open('/proc/kpageflags', 'rb', 0) as kpageflags,
	):
		for pfn in sorted(p for p, count in ours.items() if count > 1):
			if pfn in seen:
				continue
			folio = folio_pfns(kpageflags, pfn)
			seen.update(folio)
			if all(read_u64(kpagecount, p) == ours[p] for p in folio):
				result.extend(folio)
	return result


def to_ranges(pfns):
	"""Merge sorted PFNs into [first, end) ranges."""
	ranges = []
	for pfn in pfns:
		if ranges and ranges[-1][1] == pfn:
			ranges[-1][1] += 1
		else:
			ranges.append([pfn, pfn + 1])
	return ranges


def damon_write(path, value):
	with open(f'{DAMON}/{path}', 'w') as f:
		f.write(str(value))


def damon_read(path):
	with open(f'{DAMON}/{path}') as f:
		return f.read().strip()


def damon_page_out(ranges):
	"""Run DAMON once on the given PFN ranges. Our kdamond must exist already."""
	ctx = '0/contexts/0'
	scheme = f'{ctx}/schemes/0'

	damon_write('0/contexts/nr_contexts', 0)  # drop the previous setup
	damon_write('0/contexts/nr_contexts', 1)
	damon_write(f'{ctx}/operations', 'paddr')
	damon_write(f'{ctx}/monitoring_attrs/intervals/sample_us', DAMON_SAMPLE_US)
	damon_write(f'{ctx}/monitoring_attrs/intervals/aggr_us', DAMON_AGGR_US)
	damon_write(f'{ctx}/monitoring_attrs/nr_regions/max', max(1000, 4 * len(ranges)))

	damon_write(f'{ctx}/targets/nr_targets', 1)
	damon_write(f'{ctx}/targets/0/regions/nr_regions', len(ranges))
	for i, (first, end) in enumerate(ranges):
		damon_write(f'{ctx}/targets/0/regions/{i}/start', first * PAGE)
		damon_write(f'{ctx}/targets/0/regions/{i}/end', end * PAGE)

	# Match every region, regardless of its size and access frequency.
	damon_write(f'{ctx}/schemes/nr_schemes', 1)
	damon_write(f'{scheme}/action', 'pageout')
	damon_write(f'{scheme}/access_pattern/sz/max', 2**64 - 1)
	damon_write(f'{scheme}/access_pattern/nr_accesses/max', 2**32 - 1)
	damon_write(f'{scheme}/access_pattern/age/max', 2**32 - 1)

	# Recently accessed pages are only marked as old when the scheme is applied
	# for the first time, so at least two intervals are needed.
	applied, idle = 0, 0
	deadline = time.monotonic() + DAMON_ROUND_SEC
	damon_write('0/state', 'on')
	try:
		while time.monotonic() < deadline:
			time.sleep(DAMON_AGGR_US / 1e6)
			damon_write('0/state', 'update_schemes_stats')
			previous, applied = applied, int(damon_read(f'{scheme}/stats/sz_applied'))
			idle = idle + 1 if applied == previous else 0
			if applied and idle >= DAMON_IDLE_POLLS:
				break
	finally:
		damon_write('0/state', 'off')


def page_out_set_only(pids, outside):
	"""Page out set-only pages in short rounds.

	PFNs are only valid as long as the pages stay where they are, so we rescan
	after each short DAMON run instead of using one list for a long time. A
	frame can still be reused in between; then an unrelated page is paged out.
	"""
	try:
		if int(damon_read('nr_kdamonds')):
			warn(
				'DAMON sysfs interface is already in use, '
				'not paging out pages shared within the set'
			)
			return
	except FileNotFoundError:
		warn('no DAMON sysfs interface, not paging out pages shared within the set')
		return

	damon_write('nr_kdamonds', 1)
	try:
		pfns = find_set_only_pfns(pids, outside)
		while pfns:
			damon_page_out(to_ranges(pfns)[:DAMON_MAX_RANGES])
			left = find_set_only_pfns(pids, outside)
			if len(left) >= len(pfns):  # no progress, e.g. pages in active use
				warn(
					f'{len(left) * PAGE >> 10} kB shared within the set not paged out'
				)
				return
			pfns = left
	finally:
		damon_write('nr_kdamonds', 0)


# --- Swap-in -----------------------------------------------------------------


def read_shmem(pid, vma):
	"""Read the backing object of a shared VMA.

	pagemap does not show swapped-out shmem. Unlike faulting in every page,
	reading the object does not allocate its holes.
	"""
	path = f'/proc/{pid}/map_files/{vma["start"]:x}-{vma["end"]:x}'
	pos, end = vma['offset'], vma['offset'] + vma['end'] - vma['start']
	try:
		with open(path, 'rb', 0) as f:
			while pos < end:
				data = os.pread(f.fileno(), min(1 << 20, end - pos), pos)
				if not data:
					break
				pos += len(data)
	except OSError as e:
		warn(f'skipping {path}: {e.strerror}')


def fault_in(pid, vma):
	"""Fault in the swapped-out pages of a private VMA through /proc/PID/mem."""
	with open(f'/proc/{pid}/mem', 'rb', 0) as mem:
		for addr, entry in pagemap(pid, vma):
			if entry & PM_SWAP:
				try:
					os.pread(mem.fileno(), 1, addr)
				except OSError:
					pass  # e.g. unmapped in the meantime


# --- Commands ----------------------------------------------------------------


def cmd_out(args):
	outside = objects_mapped_outside(args.pids)
	page_out_exclusive(args.pids, outside)
	if not args.exclusive_only and len(args.pids) > 1:
		page_out_set_only(args.pids, outside)


def cmd_in(args):
	for pid in args.pids:
		swapped = [vma for vma in vmas(pid) if int(vma['Swap'])]
		# Start asynchronous reads for everything first, then wait for them.
		pidfd = os.pidfd_open(pid)
		for vma in swapped:
			advise(pidfd, vma, MADV_WILLNEED)
		os.close(pidfd)
		for vma in swapped:
			(read_shmem if is_shared(vma) else fault_in)(pid, vma)


def cmd_stat(args):
	for pid in args.pids:
		with open(f'/proc/{pid}/status') as f:
			fields = [
				' '.join(line.split())
				for line in f
				if line.startswith(('VmRSS', 'RssAnon', 'RssShmem', 'VmSwap'))
			]
		print(f'{pid}:', '  '.join(fields))


COMMANDS = {'out': cmd_out, 'in': cmd_in, 'stat': cmd_stat}


def main():
	parser = argparse.ArgumentParser(
		description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
	)
	parser.add_argument('command', choices=COMMANDS)
	parser.add_argument('pids', metavar='PID', type=int, nargs='+')
	parser.add_argument(
		'--exclusive-only', action='store_true', help='out: skip step 2 (do not use DAMON)'
	)
	args = parser.parse_args()
	args.pids = list(dict.fromkeys(args.pids))  # a duplicate breaks counting

	COMMANDS[args.command](args)
	if args.command != 'stat':
		cmd_stat(args)


if __name__ == '__main__':
	main()
