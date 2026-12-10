# egg-firecracker

A microVM monitor in [Egg](https://github.com/femto/egg), after
[Firecracker](https://github.com/firecracker-microvm/firecracker): it drives
Linux KVM through `/dev/kvm` to run guests.

It boots Ubuntu 24.04 from a disk image on virtio-blk to a root shell on
the serial console, with a network through a TAP device on virtio-net.

`src/kvm.egg` is the only `allow unsafe` file. It wraps `open`, `ioctl`,
`mmap`, file I/O, TAP devices and the terminal, and gives the rest of the VMM guest memory
and the vCPU's `kvm_run` page through bounds-checked methods, so device code
reading guest-controlled offsets and lengths panics or fails instead of
corrupting memory.

## Status

Stage 1: boots a Linux `vmlinux` (6.18, from Firecracker's CI) on one vCPU with
512 MiB to its serial console, as Firecracker does: the ELF at its physical
addresses, a zero page with the command line and e820 map, identity-mapped
page tables, and the vCPU already in long mode. KVM keeps the PIC, IOAPIC,
local APIC and PIT; this handles the exits for an 8250 UART at 0x3f8 and the
i8042 reset. With no disk yet, the kernel prints its boot log, panics for
want of a root file system and resets the machine:

```
$ firecracker vmlinux-6.18.62
[    0.000000] Linux version 6.18.62+ ...
[    0.000000] Hypervisor detected: KVM
[    1.798948] serial8250: ttyS0 at I/O 0x3f8 (irq = 4, base_baud = 115200) is a 16450
[    3.212700] Kernel panic - not syncing: VFS: Unable to mount root fs on unknown-block(0,0)
[vmm] the guest reset the machine (i8042) after 4848 ms and 47526 VM exits
```

With `--initrd`, the initramfs goes at the top of guest memory, as in
Firecracker, and the kernel runs its `/init`. The UART raises its
transmitter-empty and received-data interrupts on IRQ 4, and standard input
reaches it: a thread reads it and sends the bytes over a channel, and the
vCPU thread moves them into the UART's FIFO. On a terminal, input is raw
(^C goes to the guest) and ^A x stops the VMM. `tools/mkinitramfs.sh`
builds a busybox initramfs whose `/init` starts a shell on the console:

```
$ firecracker vmlinux-6.18.62 --initrd initramfs.cpio
[vmm] the console takes the keyboard: ^A x stops
...
=== busybox sh on ttyS0; exit reboots ===
~ # echo hello from $(uname -r)
hello from 6.18.62+
~ # grep ttyS /proc/interrupts
 24:        150  IO-APIC   4-edge      ttyS0
~ # exit
[vmm] the guest reset the machine (i8042) after 9492 ms and 48617 VM exits
```

With `--drive`, a disk image becomes `/dev/vda`, a virtio block device on
the virtio-mmio transport (version 2) at 0xc0000000 on IRQ 5, Firecracker's
place for its first device. Firecracker's CI kernels find virtio-mmio
devices through ACPI, not `virtio_mmio.device=` on the command line, so the
VMM writes the tables Firecracker writes (`src/acpi.egg`): an RSDP at
0xe0000, an XSDT, a hardware-reduced FADT, a MADT for the local APIC and
IOAPIC, and a DSDT whose AML describes COM1, the i8042 and the virtio device.
The queue is served when the guest writes QueueNotify, with `pread` and
`pwrite` straight between the image and guest memory; every descriptor,
length and index from the guest is checked, and a malformed request fails
alone. The image is locked (`flock`), so a second VMM on it is refused.
With no CMDLINE, `root=/dev/vda rw` is added:

```
$ firecracker vmlinux-6.18.62 --drive ubuntu-24.04.ext4
[    0.004460] ACPI: RSDP 0x00000000000E0000 000024 (v02 EGGVMM)
[    1.487871] virtio_blk virtio0: [vda] 2097152 512-byte logical blocks (1.07 GB/1.00 GiB)
[    2.937423] EXT4-fs (vda): mounted filesystem ... r/w with ordered data mode.
Welcome to Ubuntu 24.04.5 LTS!
...
ubuntu-fc-uvm login: root (automatic login)
root@ubuntu-fc-uvm:~# grep -E "virtio|ttyS" /proc/interrupts
 24:        902  IO-APIC   5-edge      virtio0
 25:        555  IO-APIC   4-edge      ttyS0
root@ubuntu-fc-uvm:~# reboot
...
[vmm] the guest reset the machine (i8042) after 32494 ms and 129066 VM exits
```

As with Firecracker, `reboot` stops the VMM; there is no guest power
management, so `poweroff` leaves the vCPU halted.

With `--tap NAME`, a TAP device on the host becomes the guest's `eth0`: a
virtio network device at 0xc0001000 on IRQ 6, MAC 06:00:AC:10:00:02, the
second `LNRO0005` in the DSDT. Both devices share the virtio-mmio
transport and virtqueue code (`src/virtq.egg`). It offers checksum and TCP
segmentation offloads both ways, as Firecracker does: the guest sends
partial checksums and segments of up to 64 KiB (`CSUM`, `HOST_TSO4/6`),
and the host may send it the same (`GUEST_CSUM`, `GUEST_TSO4/6`). The TAP
device reads and writes the virtio-net header the guest's driver uses
(`IFF_VNET_HDR`), so headers pass through as they are and the host's
kernel segments and checksums what needs it; when the driver is up, the
TAP device is told which offloads the guest took (`TUNSETOFFLOAD`).
With mergeable receive buffers (`MRG_RXBUF`), which Linux takes, a packet
goes across as many of the guest's receive buffers as it fills, and
they are given back at once; a driver that does not take them posts
chains that hold a whole packet (Linux's big packets). Measured on
Omarchy, the two receive at the same speed, about 400 MB/s into the guest. Transmit is served
when the guest notifies the queue, one `write` to the TAP per packet.
Packets from the TAP come in on a thread of their own and over a channel,
and the vCPU thread puts them into the guest's receive buffers whenever
the guest touches the device. That thread wakes an idle guest with an
edge on IRQ 6 only when the guest has buffers out and no wake is
outstanding, so the guest never gets an interrupt it cannot account for.
Firecracker's Ubuntu image sets its address from the MAC
(`fcnet.service`): 172.16.0.2/30, with the host's `tap0` at 172.16.0.1.
Plain TCP on Omarchy, nested: into the guest 217 to 377 MB/s (80 to 96
without the offloads), out of it 74 to 88 MB/s (69 to 72).

```
$ firecracker vmlinux-6.18.62 --drive ubuntu-24.04.ext4 --tap tap0
[vmm] tap tap0: eth0, MAC 06:00:ac:10:00:02
...
root@ubuntu-fc-uvm:~# ping -c 3 172.16.0.1
3 packets transmitted, 3 received, 0% packet loss, time 2036ms
root@ubuntu-fc-uvm:~# ip route add default via 172.16.0.1; apt-get update
...
Fetched 34.3 MB in 12s (2953 kB/s)
```

From the host, `ssh -i ubuntu-24.04.id_rsa root@172.16.0.2` logs in.

`test/real_mode.egg` is stage 0: a vCPU running 12 bytes of real-mode code.

With `--api-sock PATH`, the guest is configured and started through
Firecracker's API on a Unix socket, as Firecracker is (`src/api.egg`):
`PUT /boot-source`, `/drives/{id}`, `/network-interfaces/{id}`,
`/machine-config`, `/cpu-config`, `/vsock`, `/balloon`, `/entropy`, `/logger`, `/metrics`, `/mmds/config`, `/mmds` and `/actions` with `InstanceStart`, `SendCtrlAltDel` or `FlushMetrics`,
`PATCH /vm`, `/balloon`, `/balloon/statistics`, `/drives/{id}`,
`/network-interfaces/{id}` and `/mmds`, `PUT /snapshot/create`,
`PUT /snapshot/load`, and `GET /`, `/machine-config`, `/balloon` and
`/balloon/statistics` and `/mmds`,
answered 204, 200 or 400 with a `fault_message`. Drives, network interfaces, vsock, balloon and entropy device, at most 19
together; 1 to 32 vCPUs; memory from 128 to 3072 MiB.
While the guest runs the API still answers, and refuses configuration
changes; `PATCH /vm`, `PATCH /balloon`, `PATCH /balloon/statistics`,
`PATCH /drives/{id}` and `PATCH /network-interfaces/{id}` (rate limiters)
and `SendCtrlAltDel` act on the running guest. The
requests are read by a small HTTP/1.1 reader and their bodies by a small
JSON one (`src/json.egg`), as Egg's `std/http` would bring in socket
headers that clash with the externs here:

```
$ firecracker --api-sock /tmp/fc.sock &
$ curl --unix-socket /tmp/fc.sock -X PUT http://localhost/boot-source \
      -d '{"kernel_image_path": "vmlinux-6.18.62", "boot_args": "console=ttyS0 reboot=k panic=1 pci=off"}'
$ curl --unix-socket /tmp/fc.sock -X PUT http://localhost/drives/rootfs \
      -d '{"drive_id": "rootfs", "path_on_host": "ubuntu-24.04.ext4", "is_root_device": true}'
$ curl --unix-socket /tmp/fc.sock -X PUT http://localhost/network-interfaces/eth0 \
      -d '{"iface_id": "eth0", "host_dev_name": "tap0", "guest_mac": "06:00:AC:10:00:02"}'
$ curl --unix-socket /tmp/fc.sock -X PUT http://localhost/machine-config \
      -d '{"vcpu_count": 4, "mem_size_mib": 1024}'
$ curl --unix-socket /tmp/fc.sock -X PUT http://localhost/actions \
      -d '{"action_type": "InstanceStart"}'
$ curl --unix-socket /tmp/fc.sock http://localhost/
{"id": "anonymous-instance", "state": "Running", "vmm_version": "0.1.0", "app_name": "egg-firecracker"}
```

`PATCH /vm` with `{"state": "Paused"}` stops every vCPU and answers once
they all have; `"Resumed"` lets them go on, and `GET /` says which. Egg
has no signal handlers, so a vCPU is stopped as QEMU stops one: its
thread blocks SIGURG, KVM unblocks it only inside `KVM_RUN`
(`KVM_SET_SIGNAL_MASK`), and a SIGURG sent to the thread makes `KVM_RUN`
return (`KVM_EXIT_INTR`) with no handler to run. Two vCPUs busy in the
guest pause in about 12 ms.

Paused, `PUT /snapshot/create` with `snapshot_path` and `mem_file_path`
writes a snapshot (`src/snapshot.egg`): guest memory as a sparse file of
its size, only the pages with anything in them written, and a state file
of tagged sections (`src/state.egg`). It holds the VM's interrupt
controllers, PIT and clock; for each vCPU its registers, special registers,
XSAVE, XCRs, local APIC, MP state, pending events, debug registers, MSRs,
CPUID and TSC frequency; and each device's state, which the devices write
field by field, as Egg has no reflection. `tools/snapinfo.egg` lists a
state file. Ubuntu with 1 GiB snapshots in about 0.4 s, 120 MB of the
memory file written, and the state file is 39 KB. Both files are
written under temporary names, synced and renamed into place, so a
snapshot that fails leaves the old ones. The format is this VMM's own, not
Firecracker's. Two things are left out: XSAVE
is the fixed 4 KiB form, without the AMX state of hosts that have it, and
a packet from the TAP device still waiting for room in the guest's
receive buffers is lost, as if dropped on the wire.

`PUT /snapshot/load` takes the memory as `mem_file_path`, or as
Firecracker's `mem_backend`: `{"backend_type": "File", "backend_path":
...}`, the same, or `"Uffd"`, whose `backend_path` is the Unix socket of a
page fault handler (`src/uffd.egg`), as Firecracker's is. The guest's
memory is then anonymous and registered with a userfault descriptor
(`/dev/userfaultfd`, or the `userfaultfd` system call): a page the guest,
KVM or the VMM first touches stops whoever touched it until the handler
fills it (`UFFDIO_COPY`). The VMM connects to the socket and sends the
descriptor (`SCM_RIGHTS`) with the memory's layout, Firecracker's JSON
(`base_host_virt_addr`, `size`, `offset`, `page_size`), and goes on with
the restore; nothing more passes between them. A page the balloon gives
back makes a remove event for the handler. With `huge_pages: "2M"` the
memory is in huge pages, filled 2 MiB at a time (not with a balloon); a
memory file cannot be. The user needs `/dev/userfaultfd` (`setfacl -m
u:$USER:rw /dev/userfaultfd`, as Firecracker's docs have it) or
`vm.unprivileged_userfaultfd = 1` (or `CAP_SYS_PTRACE`, for the system
call), and the jailer makes
`/dev/userfaultfd` in the jail when the host has one.
`tools/uffd_handler.egg SOCKET MEM_FILE` is a handler, as Firecracker's
example `on_demand_handler` is: each page from the memory file as it is
first touched, a page whose copy must wait for a remove event tried
again, a removed range unregistered so that the guest finds it zero, a
fault it cannot serve ending the VMM (`SIGKILL` through its pidfd)
rather than leaving it waiting for ever; it
watches the VMM through a pidfd (the socket's peer), as the VMM closes
the socket once it has sent the descriptor. On Omarchy, a snapshot of
Ubuntu with 512 MiB is restored in 2 ms, the VMM then holding 2 MB; the
guest reads a file written before the snapshot, pings the host and
works, the handler serving 12,140 faults (47 MiB) and 32,511 remove events
as the balloon takes 128 MiB; loaded into huge pages, 175 faults of 2 MiB;
and a snapshot of a guest so restored, which reads every page the guest
did not touch through the handler, loads from its file.

CPU templates change what the guest is told of its CPU, as Firecracker's
do (`src/cputemplate.egg`), so that guests on hosts of several CPU models
see one set of features, and a snapshot taken on one runs on another. A
template is a list of bitmaps over CPUID registers (leaf, subleaf, `eax`
to `edx`) and MSRs, each bit `0` (cleared), `1` (set) or `x` (left);
`PUT /cpu-config` takes Firecracker's custom-template JSON
(`kvm_capabilities`, `cpuid_modifiers`, `msr_modifiers`), and
`cpu_template` in `PUT /machine-config` the static `T2` and `C3`, which
are Firecracker's, as its own JSON for them, for Intel hosts; the last of
the two is the one applied. The CPUID modifiers change the CPUID KVM
supports before each vCPU's own entries (its APIC ID and topology) are
written over it, a modifier for an entry KVM does not have stopping the
start (`T2` and `C3` too, on an Intel host without a leaf they change);
the MSR modifiers change each vCPU's MSRs as KVM has them; a
capability in `kvm_capabilities` must be one KVM has (`"!N"` takes one
off this VMM's checks, of which it has none). Firecracker refuses `T2` and
`C3` on a host other than a Skylake, Cascade Lake or Ice Lake; here the
model is only a warning, and a host that is not Intel is refused. On the
command line, `--cpu-template T2|C3|None` or `--cpu-config FILE`. A
snapshot keeps the CPUID and MSRs its guest had, so `PUT /snapshot/load`
is refused while a CPU template is set, rather than the template going
unapplied.

With `huge_pages: "2M"` in `PUT /machine-config` (`"None"`, the
default, otherwise), or `--huge-pages` on the command line, the guest's
memory is in huge pages of 2 MiB, as Firecracker's is
(`MAP_HUGETLB`, anonymous): fewer pages for the host and KVM to map, so
fewer TLB misses. `mem_size_mib` must then be even. The pages come from
those the host has reserved (`sysctl vm.nr_hugepages`), and all the
guest's are reserved as its memory is mapped: too few free, and the VMM
says how many it needs and stops before the guest runs, rather than
failing as the guest touches its memory. As in Firecracker, a balloon is
refused with huge pages (a page given back would be a whole 2 MiB or
nothing). Snapshots and diffs work as without; a snapshot is loaded into
ordinary pages (Firecracker loads huge pages only through UFFD), and
`GET /machine-config` then says `"None"`. Too few huge pages is told from
a mapping that failed otherwise by its `ENOMEM` (`@errno()`). On
Omarchy, with 640 huge pages reserved, a 512 MiB guest early in its boot
holds 23 of them and has the other 233 reserved; Ubuntu with 1 GiB,
dirty pages tracked, a drive, `tap0` and entropy boots in 8 s, pings the
host and reads `/dev/hwrng`; a full snapshot and a diff are taken and the
full one loaded; and a guest of 1.5 GiB stops at once, asking for 768
pages.

With `track_dirty_pages` (in `PUT /machine-config`, or at
`PUT /snapshot/load`), a snapshot may be a diff (`"snapshot_type":
"Diff"`): its memory file holds only the pages written since the
snapshot before (or the start, or the load), each written even when it
is zero, the rest left holes. KVM logs the pages the guest writes
(`KVM_MEM_LOG_DIRTY_PAGES`, read and cleared with `KVM_GET_DIRTY_LOG`);
the VMM marks those it writes itself, which KVM does not see: disk reads,
frames and packets put in the guest's buffers, pages the balloon gives
back. Any snapshot of a tracked guest takes both, so the next diff
starts from it; one that fails gives them back. As with Firecracker's
`rebase-snap`, `tools/rebase.egg BASE DIFF` lays a diff onto the full
memory file before it (copying its data, found with `SEEK_DATA` and
`SEEK_HOLE`, so it needs a filesystem with holes, as ext4 and tmpfs
are), and the result loads with the diff's state file. Nothing in the
files tells a diff from a merged one, as in Firecracker: the merged
file must be the one loaded, as the diff alone has holes where the
guest's memory was. The tool fails (its status not 0) when it cannot
merge, and the base may then be merged in part, so keep a copy until
it has. On Omarchy, with
Ubuntu in 1 GiB: a full snapshot takes 117 MB on disk, a diff 4 s later
4 MB in 41 ms; loaded from the merged file, the guest goes on from where
the diff was taken, diffs again, and a second merge loads the same way.

`PUT /snapshot/load` with `snapshot_path`, `mem_file_path` and
`resume_vm`, in a new VMM before `InstanceStart`, starts the guest from a
snapshot instead of a kernel. The drives and network interfaces are the
ones configured (`PUT /drives/{id}`, `/network-interfaces/{id}`), as many as the
snapshot had and offering the same features. The vCPUs and memory are
the snapshot's: the memory file mapped (copy-on-write, so the guest reads
a page from it, through the page cache, only when it first touches it,
and its writes never reach the file), the interrupt controllers, PIT and
clock set, and each vCPU given its state in the order KVM wants it. Then
the devices are loaded, each ready queue's rings checked against guest
memory. The guest comes up paused unless `resume_vm`. A guest snapshotted
in one VMM, which is then killed, goes on in another from the instruction
it stopped at: a shell loop printing a count every half second continues
from the next number, its network answers, and a snapshot of the restored
guest restores again. Before the load is answered, the state file is
checked whole: every section there and of its size, the devices' read as
they will be, the drive and interface counts, the memory's size in whole
MiB within the limits and the memory file's. KVM taking the vCPUs' and
VM's state comes after the answer; should it refuse, the VMM says why and
stops. Mapping rather than reading the memory sets a 1 GiB guest's memory
up in 0 to 2 ms, against reading all of it: the restored guest prints its
first line in 140 ms rather than 300 to 580, and the VMM holds 28 MB rather
than 1 GB, until the guest touches more. While the guest runs, the
memory file's contents must not change (writing into it or cutting it
short corrupts the guest or kills the VMM); renaming, removing or
replacing it is safe, as the mapping keeps the file it was made from, so
a new snapshot to the same path, written beside it and renamed over it,
is too.

`SendCtrlAltDel` presses Ctrl, Alt and Del on the keyboard behind the
i8042 (`src/i8042.egg`, after Firecracker's): systemd takes it as a request
to reboot, and the guest's reset through the i8042 ends the VMM.

Each drive and network interface is a virtio-mmio device in a slot of its
own, as Firecracker lays them out: slot k's registers at
`0xc0000000 + k * 0x1000` and its interrupt on IRQ `5 + k`, up to the
IOAPIC's 23, each with its node in the DSDT. The root drive takes slot 0,
so it is `/dev/vda`; the other drives follow (`/dev/vdb` and on), then the
network interfaces (`eth0`, `eth1` and on), each with a TAP device and a
receive thread of its own. A drive with `is_read_only` (or `--ro-drive`)
offers `VIRTIO_BLK_F_RO` and refuses writes; its image is opened read-only
and locked shared, so guests can share one image none of them writes,
while a guest that writes it has it to itself. A read-only root drive is
mounted with `root=/dev/vda ro` (on the command line, with no CMDLINE). An interface given no `guest_mac` gets
06:00:AC:10:00:02, then :03 and on. On the command line, `--drive` and
`--tap` may be given again. With two drives and two TAP devices, Ubuntu
mounts the second drive, and 200 MB pulled from each interface at once
arrive at 98 and 112 MB/s.

With `vcpu_count` above 1, or `--vcpus N`, each vCPU runs on a thread of its
own. The MADT lists a local APIC for each and their CPUID gives each its
APIC ID, in one package of N cores; vCPU 0 starts at the kernel's entry and
the kernel starts the others with INIT and SIPI, which KVM handles. The
devices are one value (`src/devices.egg`) in a channel that holds one: a
vCPU thread takes it for an exit and puts it back, so exits reach the
devices one at a time, with no lock, as Egg's threads share nothing
mutable. With 4 vCPUs Ubuntu reaches its login as fast as with
Firecracker, and four shell loops in parallel take 1.6 s against 5.3 s on
one vCPU.

With `PUT /vsock` (`guest_cid`, `uds_path`), or `--vsock PATH` with CID 3,
the guest gets a virtio-vsock device in the slot after the network
interfaces (`src/vsock.egg`), and the host reaches it through Unix
sockets as Firecracker's hybrid vsock does. A guest's connection to the
host's (CID 2) port P goes to the socket named PATH, `_` and P in decimal
(`/tmp/v.sock_5000` for port 5000 of `/tmp/v.sock`); a host program reaches
the guest's port P by connecting to `PATH` and sending `CONNECT P\n`, and
gets `OK L\n` back, L the host's port for it. The device keeps each
connection's state and the protocol's credit: the guest is sent no more
than it has room for, and told how much of what it sent has reached the
host. The sockets belong to a thread of their own, the muxer, that waits
on all of them with `poll` and trades with the device over two channels:
what the guest asks (connect, write, shut, close) one way, what the host
did (connected, data, written, end of data) the other, with a pipe to
wake the muxer. Once the driver is up, the muxer raises the device's
interrupt whenever it has told the device something, and the vCPU thread
takes what it was told whenever the guest touches the device.
Connecting to a socket can block, so each connect runs on a thread of its
own. Each side can stop sending and still receive (`SHUTDOWN` with one
flag, `shutdown(SHUT_WR)` on the socket), and a close waits for what was
written to reach the socket. Measured on Omarchy with Ubuntu: 200 MB each
way, guest to host and host to guest, arrive whole (the same MD5) at 100
to 225 MB/s, and eight connections at once all complete.

A microVM with vsock snapshots and restores as Firecracker's does. The
snapshot holds the device's queues, not its connections, whose host
sides are sockets of the VMM that took it. The VMM that loads it has its
own vsock (`PUT /vsock` before the load, as with drives; the snapshot and
the configuration must agree on having one), and once the guest is
restored the device sends it a `TRANSPORT_RESET` on its event queue:
Linux drops its connections and reads its CID again, and its listening
sockets stay. On Omarchy: a guest connection held open across the
snapshot fails at its next send in the restored guest (`ENOTCONN`), a
guest program listening before the snapshot answers through the new
VMM's socket, and a new guest connection reaches the new VMM's
`PATH_5000`.

With `PUT /balloon` (`amount_mib`, `deflate_on_oom`,
`stats_polling_interval_s`), the guest gets a virtio balloon device in
the slot after vsock (`src/balloon.egg`), as Firecracker's: the host asks
the guest for `amount_mib` of its memory (at most all of it, checked at
`InstanceStart`, at a load and at each `PATCH` once running), at the
start or at any time with `PATCH /balloon`, and Linux's driver takes that many pages from its
own use and hands their numbers to the device, which gives them back to
the host (`madvise(MADV_DONTNEED)`), so the VMM's memory shrinks. A
smaller amount gives pages back to the guest, which needs nothing of the
host. With `deflate_on_oom` the guest may take them back itself when out
of memory. With statistics, the driver's memory statistics are fetched
every interval (`PATCH /balloon/statistics` changes it, but once the
guest runs not to or from 0: whether there are statistics is set before
the start, as the device's statistics queue is there or not) and served by
`GET /balloon/statistics`, with the pages asked and held. What the API
thread sets and reads is Atomics the device shares with it: the API
thread stores the new amount and raises the device's interrupt; the
interrupt brings the guest's next access to the device, where the device
tells the driver of the new amount (a configuration change). A thread of its own times the statistics in the same way.
The balloon is in snapshots, and the VMM that loads one needs it
configured alike. On Omarchy, Ubuntu with 1 GiB, after a program
dirtied 700 MiB and exited: the VMM held 852 MB, and inflating to 700 MiB
took 1.1 s and brought it to 152 MB; deflated, the guest used the 700
MiB again. A snapshot of a guest of 1 GiB with 500 MiB in the balloon
writes a memory file of 1 GiB that takes 228 MB on disk: the pages given
back are zeros, left as holes.

With `PUT /entropy` (`rate_limiter`), or `--entropy` on the command
line, the guest gets a virtio entropy device (virtio-rng) in the slot
after the balloon (`src/entropy.egg`), as Firecracker's: the driver hands
over buffers, and the device fills each with random bytes from the host
kernel (`getrandom`), straight into guest memory; the guest's kernel takes
it as its hardware RNG (`/dev/hwrng`). A chain with a buffer the device
may not write, or one outside guest memory, is given back with nothing
written. Its rate limiter counts each request as an operation and its
bytes against the bandwidth, as the drives' do. The device is in
snapshots, and the VMM that loads one needs it configured alike. Its
metrics are Firecracker's `entropy` group. On Omarchy, Ubuntu takes
`virtio_rng.0` as its current RNG and reads 20 KiB from `/dev/hwrng` in
0.12 s, and in 1.97 s with a limit of 1000 bytes per 100 ms (304 requests
held, each taken up again by the timer); after a snapshot is loaded,
`/dev/hwrng` reads on.

A drive's `rate_limiter`, and an interface's `rx_rate_limiter` and
`tx_rate_limiter`, hold it to Firecracker's two token buckets
(`src/limiter.egg`): `bandwidth` in bytes and `ops` in requests or
frames, each with a `size`, a `refill_time` in ms to fill it from empty,
and a `one_time_burst` spent first (`size` up to 2^32, unknown fields
refused). A request a bucket cannot pay for
stops the queue there, left on the ring (a frame from the TAP device
waits in its port); the device's timer thread raises its interrupt at
the earliest time one of its queues may go on, and the access that
brings takes up where it stopped. A request larger than the bucket goes
once it is full, leaving it in debt. `PATCH /drives/{id}` and `PATCH
/network-interfaces/{id}` change a running device's limiters: the
buckets given replace its own, `null` turns one or the whole limiter
off, and what is left out stays. The API thread hands the change to the
main thread, which sets it on the devices between exits before the PATCH
is answered. Drive requests and transmitted frames a limiter held on a
ring when a snapshot was taken are served once the guest is restored; a
received frame it held is not in the snapshot, and is lost as one
dropped on the wire. On Omarchy, a
drive at 10 MiB/s reads 40 MiB in 3.0 s (the first 10 MiB at once), PATCHed to
20 MiB/s 60 MiB in 2.0 s, and at 100 operations per second 300 reads of 4
KiB in 2.0 s; a snapshot taken mid-read under a limit of 1 MiB/s, restored
in another VMM with none, finishes the read. Over `tap0`, an interface
limited to 5 MiB/s for transmit and 10 MiB/s for receive sends 30 MiB in
5.0 s and receives 30 MiB in 2.0 s; PATCHed to 10 for transmit and 5 for
receive, 2.0 s and 5.0 s; with both PATCHed to `null`, 0.23 s and 0.12 s.

`PUT /logger` (`log_path`, `level`, `show_level`) and `PUT /metrics`
(`metrics_path`) set up Firecracker's log and metrics, each a file or
FIFO that must be there already. From the logger's answer on, the VMM's
own messages go to its log, those within its level (Off, Error,
Warning, Info, Debug, Trace), with `[INFO]` and the like before them when
`show_level`; the guest's console stays on standard output.
(`show_log_origin` and `module` are refused when set: this log has
neither.) The metrics file gets a line of JSON every minute and at
`PUT /actions` `FlushMetrics` (`src/metrics.egg`), with Firecracker's
names: the time, then each counter since the line before, the drives'
together (`block`) and each by its id (`block_rootfs`), the network
interfaces' the same way (`net`, `net_eth0`), the vCPUs' exits, vsock's,
the balloon's and the entropy device's. The devices count as they go; the main thread takes
them between exits to write the line and clear the counters, as it does
for a snapshot. On Omarchy, a FlushMetrics after the guest read 20 MiB
from a second drive gives `block_data` 20971520 `read_bytes`.

The microVM metadata service (MMDS) is Firecracker's too
(`src/mmds.egg`): `PUT /mmds/config` names the network interfaces it
answers on, its version (V1, or V2 with session tokens) and its
link-local address (169.254.169.254 by default), and `PUT /mmds` and
`PATCH /mmds` (a JSON merge patch) set its JSON store at any time; while
the guest runs, the main thread gives the devices the new store before
the request is answered. On those interfaces, a frame
the guest sends to that address never reaches the TAP device: the VMM
answers ARP for it, and runs a small TCP stack and HTTP server of its
own for port 80. Its frames go into the guest's receive buffers before
new frames from the TAP device; a frame from the TAP already waiting for
room goes first, as it only waits for that. `GET /a/b` walks the store: a string comes back as it
is, an object as its keys one per line, with `/` after each key whose
value is an object, and any
value as JSON with `Accept: application/json`. V2 wants a token from
`PUT /latest/api/token` (`X-metadata-token-ttl-seconds`, refused with
`X-Forwarded-For`) in each GET's `X-metadata-token`. On Omarchy, Ubuntu's
curl, after `ip route add 169.254.169.254 dev eth0`, is refused without a
token (401), gets one, reads the AMI id, the keys, the meta-data as JSON
and a two-line user-data, and after a `PATCH /mmds` from the host reads
the new value; the guest's other traffic goes on to the TAP as before.

`build/jailer` is Firecracker's jailer (`src/jail.egg`, `src/jailer.egg`):
run as root, it sets up a jail for one microVM and then becomes the VMM
in it. It makes the jail's root, `DIR/firecracker/ID/root` (DIR
`/srv/jailer` by default), gives it to `--uid` and `--gid`, and copies
the VMM in; with `--cgroup FILE=VALUE`, puts itself in a cgroup v2 of its
own (`firecracker/ID`) with those files written; sets
`--resource-limit`s, joins `--netns`, and with `--daemonize` and
`--new-pid-ns` detaches and starts the VMM as the first process of a PID
namespace of its own (its PID in `firecracker.pid` beside the root).
Then, in a mount namespace of its own, it makes the jail's root its root
with `pivot_root`, the old one unmounted, makes `/dev/kvm`,
`/dev/net/tun` and `/dev/urandom` in it for the uid, drops its groups,
takes the gid and uid, and runs the VMM with the arguments after `--`.
The jail holds no shared libraries, so the VMM it runs is linked
statically, as Firecracker's is: `CC=tools/cc-static.sh eggc build
--release src/main.egg -o build/firecracker`. On Omarchy, jailed as uid
1000 with a 1.5 GiB memory cgroup, 64 processes and 1024 open files, the
VMM boots Ubuntu through its socket at `/api.sock` in the jail; from
outside it runs as uid 1000 with no groups, is PID 1 of its own PID
namespace, has a mount namespace of one mount (against the host's 32),
sees only `api.sock dev firecracker rootfs.ext4 vmlinux` as `/`, and its
cgroup and limits are those asked.

The VMM filters its own system calls with seccomp (`src/seccomp.egg`), as
Firecracker does: once the VM is set up, before the device and vCPU
threads start, every thread (the API's, already running, too) may make only the 47 calls the VMM needs from then on, `ioctl` only
with the 30 requests used once running (`KVM_RUN`, the interrupt lines, a
snapshot's reads of KVM's state, the TAP's offloads, the terminal's) and
`socket` only for `AF_UNIX`; another architecture's calls are refused
too. Anything else kills the process (`SIGSYS`). `--seccomp-log` lets
x86_64's other calls through and has the kernel log each (`journalctl -k`, `audit:
type=1326 ... syscall=N`), for finding what a new feature needs
(another architecture's are still killed); `--no-seccomp` installs none. The list is what an `strace -ff` of the VMM
driven through every feature showed it making once running, and what the
code reaches that the trace did not. On Omarchy, with the filter killing,
the VMM boots Ubuntu through the API with two vCPUs, two drives (one
rate-limited), a TAP with MMDS, vsock, the balloon and metrics, is paused,
snapshotted, resumed and rebooted, and loads that snapshot; on the
command line it boots on a terminal, takes a login and stops with `^A x`,
the terminal's settings put back; in LOG mode the same runs log nothing.
The statically linked VMM makes the same calls.

## Running

Needs x86_64 Linux with KVM (`/dev/kvm` readable and writable) and a C
compiler. Nested virtualization works, e.g. a Linux VM in VMware Fusion with
"Enable hypervisor applications in this virtual machine".

```bash
eggc build --release src/main.egg -o build/firecracker
CC=tools/cc-static.sh eggc build --release src/main.egg -o build/firecracker   # for the jailer
eggc build --release src/jailer.egg -o build/jailer
eggc build --release tools/uffd_handler.egg --pkg firecracker=src -o build/uffd_handler   # a page fault handler for Uffd loads
./build/firecracker vmlinux [--initrd FILE] [--drive FILE | --ro-drive FILE]... [--tap NAME]... [--vsock PATH] [--vcpus N] [--entropy] [--huge-pages] [--cpu-template T2|C3|None | --cpu-config FILE] [--no-seccomp | --seccomp-log] [CMDLINE]
./build/firecracker --api-sock PATH [--no-seccomp | --seccomp-log]
tools/mkinitramfs.sh build/initramfs.cpio   # a busybox initramfs for --initrd
eggc run test/real_mode.egg --pkg firecracker=src
```

`test/console.egg`, `test/initrd.egg`, `test/serial.egg`,
`test/virtio_blk.egg`, `test/virtio_net.egg`, `test/acpi.egg`,
`test/json.egg`, `test/i8042.egg`, `test/cpuid.egg`, `test/snapshot.egg`,
`test/vsock.egg`, `test/balloon.egg`, `test/entropy.egg`, `test/cputemplate.egg`, `test/limiter.egg`, `test/metrics.egg`, `test/mmds.egg`, `test/jail.egg`, `test/seccomp.egg`, `test/diff.egg` and `test/api.egg` need no KVM (`test/diff.egg` needs Linux, for its holes) (the API test makes a round
trip over a real Unix socket): the virtio tests drive the devices as Linux's drivers do, on a buffer
as guest memory, with a temporary file as the disk and a pipe as the TAP
device; the balloon test holds the API's side of the device's state; the entropy test drives the device as Linux's virtio_rng does; the vsock test plays the muxer over the device's channels; the seccomp test runs the filter's program as the kernel would; and the ACPI test follows the tables from the RSDP.
`run-omarchy.sh [--initramfs | --ubuntu]` syncs this and the Egg compiler
to a Linux VM over ssh, builds there and boots; `--ubuntu` boots a copy of
Firecracker's `ubuntu-24.04.ext4`, so the guest's writes never reach the
original.

## Notes

Egg has no C struct layout yet, so the KVM structs are byte buffers with
fields at their offsets from `<linux/kvm.h>`. `ioctl` is variadic in C; it is
declared with one fixed integer argument, which x86_64 passes the same way.
The kernel is read with `open` and `mmap` rather than the `fs` capability:
using `fs` makes the generated C include `<fcntl.h>`, whose variadic `open`
clashes with the `extern fn open` here. For the same reason a temporary disk
for tests is made with `creat`, not `mkstemp`, which `<stdlib.h>` declares
with a `char *`.
