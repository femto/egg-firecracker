# Probes /dev/kvm on an arm64 host: API version, capabilities, the vGIC,
# vCPU init, and a four-instruction guest that stores to MMIO.
import ctypes, fcntl, mmap, os, platform, struct, sys

def check(name, f):
    try:
        r = f()
        print(f"OK   {name}: {r}")
        return r
    except OSError as e:
        print(f"FAIL {name}: {e}")
        return None

if not os.path.exists("/dev/kvm"):
    print("FAIL /dev/kvm does not exist")
    sys.exit(1)
kvm = os.open("/dev/kvm", os.O_RDWR | os.O_CLOEXEC)
check("KVM_GET_API_VERSION", lambda: fcntl.ioctl(kvm, 0xAE00, 0))
if platform.machine() != "aarch64":
    sys.exit(0)

caps = {"ONE_REG": 70, "ARM_PSCI_0_2": 102, "IRQFD": 32, "IOEVENTFD": 36,
        "NR_VCPUS": 9, "ARM_VM_IPA_SIZE": 165, "DEVICE_CTRL": 89}
for n, c in caps.items():
    check(f"CHECK_EXTENSION {n}", lambda c=c: fcntl.ioctl(kvm, 0xAE03, c))

vm = check("KVM_CREATE_VM", lambda: fcntl.ioctl(kvm, 0xAE01, 0))
if vm is None:
    sys.exit(1)

# KVM_CREATE_DEVICE with KVM_CREATE_DEVICE_TEST: vGICv3 (7), vGICv2 (5)
for name, t in (("vGICv3", 7), ("vGICv2", 5)):
    check(f"CREATE_DEVICE test {name}",
          lambda t=t: fcntl.ioctl(vm, 0xC00CAEE0, bytearray(struct.pack("<III", t, 0, 1)), True))

GPA = 0x80000000
mem = mmap.mmap(-1, 0x10000, mmap.MAP_PRIVATE | mmap.MAP_ANONYMOUS)
# mov x0, #0x42; movz x1, #0x1000, lsl #16; str x0, [x1]; b .
mem[0:16] = struct.pack("<4I", 0xD2800840, 0xD2A20001, 0xF9000020, 0x14000000)
host = ctypes.addressof(ctypes.c_char.from_buffer(mem))
region = bytearray(struct.pack("<IIQQQ", 0, 0, GPA, 0x10000, host))
check("SET_USER_MEMORY_REGION", lambda: fcntl.ioctl(vm, 0x4020AE46, region, True))

vcpu = check("KVM_CREATE_VCPU", lambda: fcntl.ioctl(vm, 0xAE41, 0))
if vcpu is None:
    sys.exit(1)
init = bytearray(32)
check("ARM_PREFERRED_TARGET", lambda: fcntl.ioctl(vm, 0x8020AEAF, init, True))
target = struct.unpack_from("<I", init)[0]
print(f"     target = {target}")
struct.pack_into("<I", init, 4, 1 << 2)  # KVM_ARM_VCPU_PSCI_0_2
check("ARM_VCPU_INIT (PSCI 0.2)", lambda: fcntl.ioctl(vcpu, 0x4020AEAE, init, True))

pc = ctypes.c_uint64(GPA)
pc_id = 0x6000000000000000 | 0x0030000000000000 | 0x00100000 | (256 // 4)
one = bytearray(struct.pack("<QQ", pc_id, ctypes.addressof(pc)))
check("SET_ONE_REG pc", lambda: fcntl.ioctl(vcpu, 0x4010AEAC, one, True))

size = fcntl.ioctl(kvm, 0xAE04, 0)
run = mmap.mmap(vcpu, size, mmap.MAP_SHARED, mmap.PROT_READ | mmap.PROT_WRITE)
if check("KVM_RUN", lambda: fcntl.ioctl(vcpu, 0xAE80, 0)) is None:
    sys.exit(1)
reason = struct.unpack_from("<I", run, 8)[0]
addr, data, length, write = struct.unpack_from("<Q8sIB", run, 32)
print(f"     exit_reason={reason} (6 = MMIO) addr={addr:#x} "
      f"data={int.from_bytes(data[:length], 'little'):#x} len={length} write={write}")
ok = reason == 6 and addr == 0x10000000 and write == 1 and data[0] == 0x42
print("RESULT: guest ran and exited on MMIO" if ok else "RESULT: unexpected exit")
sys.exit(0 if ok else 1)
