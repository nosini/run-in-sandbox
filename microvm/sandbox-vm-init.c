/*
 * sandbox-vm-init — Freestanding static x86_64 guest PID 1 for --microvm.
 *
 * Zero libc / dynamic dependencies. Runs from the cached per-kernel initramfs:
 *   1. Mounts devtmpfs, proc, sysfs.
 *   2. Extracts virtio_mmio.device=... from /proc/cmdline and loads kernel
 *      modules listed in /mods/order via finit_module(2).
 *   3. Mounts /dev/root (virtiofs, read-only) and reads /newroot/etc/sandbox-vm-manifest.
 *   4. Mounts declared virtiofs shares and tmpfs directories, chroots into /newroot.
 *   5. Configures loopback (127.0.0.1/8), sets RLIMIT_CORE=0, and grants the
 *      unprivileged guest user access to /dev/dri/renderD128 and /dev/ntsync.
 *   6. Connects to host supervisor via AF_VSOCK (ctrl_port), runs the optional
 *      Venus GPU readiness probe, sends its result, and waits for "PROCEED\n".
 *   7. Drops to unprivileged uid:gid, runs the workload, reports "EXIT N\n" to
 *      the supervisor, syncs/unmounts cleanly, and exits KVM via reboot(RESTART).
 */
#include <stdint.h>
#include <stddef.h>

static inline long sc6(long n, long a1, long a2, long a3, long a4, long a5, long a6) {
    long ret;
    register long r10 __asm__("r10") = a4;
    register long r8  __asm__("r8")  = a5;
    register long r9  __asm__("r9")  = a6;
    __asm__ volatile ("syscall"
        : "=a"(ret)
        : "a"(n), "D"(a1), "S"(a2), "d"(a3), "r"(r10), "r"(r8), "r"(r9)
        : "rcx", "r11", "memory");
    return ret;
}

#define SYS_read         0
#define SYS_write        1
#define SYS_open         2
#define SYS_close        3
#define SYS_ioctl       16
#define SYS_pipe        22
#define SYS_dup2        33
#define SYS_nanosleep   35
#define SYS_socket      41
#define SYS_connect     42
#define SYS_fork        57
#define SYS_execve      59
#define SYS_exit        60
#define SYS_wait4       61
#define SYS_kill        62
#define SYS_chdir       80
#define SYS_mkdir       83
#define SYS_chmod       90
#define SYS_setgroups  116
#define SYS_setresuid  117
#define SYS_setresgid  119
#define SYS_setrlimit  160
#define SYS_chroot     161
#define SYS_sync       162
#define SYS_mount      165
#define SYS_umount2    166
#define SYS_reboot     169
#define SYS_openat     257
#define SYS_mkdirat    258
#define SYS_finit_module 313

#define O_RDONLY    0
#define O_CREAT     0x40
#define O_EXCL      0x80
#define O_NONBLOCK  0x800
#define O_DIRECTORY 0x10000
#define O_NOFOLLOW  0x20000
#define O_CLOEXEC   0x80000

#define ENOENT      2
#define ENOTDIR     20
#define EISDIR      21
#define EINVAL      22
#define EOVERFLOW   75
#define MS_RDONLY 1
#define MS_NOSUID 2
#define MS_NODEV  4
#define MS_NOEXEC 8
#define MS_REMOUNT 32
#define MS_BIND   4096
#define MS_MOVE   8192
#define MNT_DETACH 2

#define AF_INET   2
#define AF_INET6 10
#define AF_VSOCK  40
#define SOCK_STREAM 1
#define SOCK_DGRAM  2
#define VMADDR_CID_HOST 2

#define RLIMIT_CORE   4
#define RLIMIT_NOFILE 7

#define SIOCADDRT      0x890b
#define SIOCGIFFLAGS   0x8913
#define SIOCSIFFLAGS   0x8914
#define SIOCSIFADDR    0x8916
#define SIOCSIFNETMASK 0x891c
#define SIOCGIFINDEX   0x8933
#define IFF_UP         0x1
#define IFF_RUNNING    0x40
#define RTF_UP         0x1
#define RTF_GATEWAY    0x2

#define LINUX_REBOOT_MAGIC1 0xfee1deadL
#define LINUX_REBOOT_MAGIC2 672274793L
#define LINUX_REBOOT_CMD_RESTART 0x01234567L

struct rlimit_u64 {
    uint64_t rlim_cur;
    uint64_t rlim_max;
};

struct sockaddr_vm {
    uint16_t svm_family;
    uint16_t svm_reserved1;
    uint32_t svm_port;
    uint32_t svm_cid;
    uint8_t  svm_flags;
    uint8_t  svm_zero[3];
};

struct sockaddr_in_min {
    uint16_t sin_family;
    uint16_t sin_port;
    uint32_t sin_addr;
    uint8_t  sin_zero[8];
};

struct ifreq_min {
    char ifr_name[16];
    union {
        struct sockaddr_in_min addr;
        short flags;
        int ifindex;
        uint8_t pad[24];
    } ifr_ifru;
};

struct timespec_min {
    long tv_sec;
    long tv_nsec;
};

struct rtentry_min {
    unsigned long rt_pad1;
    struct sockaddr_in_min rt_dst;
    struct sockaddr_in_min rt_gateway;
    struct sockaddr_in_min rt_genmask;
    unsigned short rt_flags;
    short rt_pad2;
    unsigned long rt_pad3;
    unsigned char rt_tos;
    unsigned char rt_class;
    short rt_pad4[3];
    short rt_metric;
    char *rt_dev;
    unsigned long rt_mtu;
    unsigned long rt_window;
    unsigned short rt_irtt;
    unsigned short rt_pad5[3];
};

struct in6_ifreq_min {
    uint8_t ifr6_addr[16];
    uint32_t ifr6_prefixlen;
    int ifr6_ifindex;
};

struct in6_rtmsg_min {
    uint8_t rtmsg_dst[16];
    uint8_t rtmsg_src[16];
    uint8_t rtmsg_gateway[16];
    uint32_t rtmsg_type;
    uint16_t rtmsg_dst_len;
    uint16_t rtmsg_src_len;
    uint32_t rtmsg_metric;
    unsigned long rtmsg_info;
    uint32_t rtmsg_flags;
    int rtmsg_ifindex;
};

static size_t slen(const char *s) {
    size_t n = 0;
    while (s[n]) n++;
    return n;
}

static void mzero(void *p, size_t n) {
    uint8_t *b = (uint8_t *)p;
    for (size_t i = 0; i < n; i++) b[i] = 0;
}

static void mcpy(void *dst, const void *src, size_t n) {
    uint8_t *d = (uint8_t *)dst;
    const uint8_t *s = (const uint8_t *)src;
    for (size_t i = 0; i < n; i++) d[i] = s[i];
}

static int starts_with(const char *s, const char *p) {
    while (*p) {
        if (*s++ != *p++) return 0;
    }
    return 1;
}

static int streq(const char *a, const char *b) {
    while (*a && *b) {
        if (*a++ != *b++) return 0;
    }
    return *a == *b;
}

static void write_all(long fd, const char *s, size_t len) {
    size_t off = 0;
    while (off < len) {
        long w = sc6(SYS_write, fd, (long)(s + off), (long)(len - off), 0, 0, 0);
        if (w <= 0) break;
        off += (size_t)w;
    }
}

static void pstr(const char *s) {
    write_all(2, s, slen(s));
}

static void pnum(long v) {
    char buf[32];
    int i = 31;
    buf[i--] = 0;
    int neg = 0;
    if (v < 0) { neg = 1; v = -v; }
    if (v == 0) buf[i--] = '0';
    while (v > 0) { buf[i--] = (char)('0' + (v % 10)); v /= 10; }
    if (neg) buf[i--] = '-';
    pstr(&buf[i + 1]);
}

static uint32_t parse_u32(const char *s) {
    uint32_t v = 0;
    while (*s >= '0' && *s <= '9') {
        v = v * 10U + (uint32_t)(*s - '0');
        s++;
    }
    return v;
}

static long read_file(const char *path, char *buf, size_t cap) {
    long fd = sc6(SYS_open, (long)path, O_RDONLY, 0, 0, 0, 0);
    if (fd < 0) return fd;
    size_t total = 0;
    while (total + 1 < cap) {
        long n = sc6(SYS_read, fd, (long)(buf + total), (long)(cap - 1 - total), 0, 0, 0);
        if (n <= 0) break;
        total += (size_t)n;
    }
    sc6(SYS_close, fd, 0, 0, 0, 0, 0);
    buf[total] = '\0';
    return (long)total;
}

static long read_file_exact(const char *path, char *buf, size_t cap) {
    long fd = sc6(SYS_open, (long)path, O_RDONLY, 0, 0, 0, 0);
    if (fd < 0) return fd;
    size_t total = 0;
    while (total + 1 < cap) {
        long n = sc6(SYS_read, fd, (long)(buf + total), (long)(cap - 1 - total), 0, 0, 0);
        if (n < 0) {
            sc6(SYS_close, fd, 0, 0, 0, 0, 0);
            return n;
        }
        if (n == 0) break;
        total += (size_t)n;
    }
    if (total + 1 >= cap) {
        char extra = 0;
        long more = sc6(SYS_read, fd, (long)&extra, 1, 0, 0, 0);
        if (more > 0) {
            sc6(SYS_close, fd, 0, 0, 0, 0, 0);
            return -EOVERFLOW;
        }
    }
    sc6(SYS_close, fd, 0, 0, 0, 0, 0);
    buf[total] = '\0';
    return (long)total;
}

static void extract_virtio_mmio_params(char *out, size_t out_cap) {
    char cmd[2048];
    long n = read_file("/proc/cmdline", cmd, sizeof(cmd));
    if (n <= 0) { out[0] = 0; return; }
    size_t pos = 0;
    const char *p = cmd;
    while (*p) {
        while (*p == ' ' || *p == '\n' || *p == '\t') p++;
        if (!*p) break;
        const char *start = p;
        while (*p && *p != ' ' && *p != '\n' && *p != '\t') p++;
        if (starts_with(start, "virtio_mmio.device=")) {
            const char *arg = start + 12; /* "device=..." */
            size_t len = (size_t)(p - arg);
            if (pos + len + 2 < out_cap) {
                if (pos > 0) out[pos++] = ' ';
                mcpy(out + pos, arg, len);
                pos += len;
            }
        }
    }
    out[pos] = 0;
}

static void load_mod(const char *path, const char *params) {
    long fd = sc6(SYS_open, (long)path, O_RDONLY, 0, 0, 0, 0);
    if (fd < 0) {
        pstr("sandbox-vm-init: open module failed "); pstr(path); pstr(" "); pnum(fd); pstr("\n");
        return;
    }
    long rc = sc6(SYS_finit_module, fd, (long)params, 0, 0, 0, 0);
    sc6(SYS_close, fd, 0, 0, 0, 0, 0);
    if (rc < 0 && rc != -17 /* EEXIST */) {
        pstr("sandbox-vm-init: finit_module failed "); pstr(path); pstr(" "); pnum(rc); pstr("\n");
    }
}

static void load_modules(void) {
    char mmio_params[1024];
    extract_virtio_mmio_params(mmio_params, sizeof(mmio_params));

    char order[4096];
    long n = read_file("/mods/order", order, sizeof(order));
    if (n <= 0) {
        pstr("sandbox-vm-init: missing /mods/order\n");
        return;
    }
    char *p = order;
    while (*p) {
        char *line = p;
        while (*p && *p != '\n') p++;
        if (*p == '\n') *p++ = '\0';
        if (!*line) continue;
        const char *params = starts_with(line, "/mods/virtio_mmio.ko")
                          || (slen(line) >= 14 && streq(line + slen(line) - 14, "virtio_mmio.ko"))
                           ? mmio_params : "";
        load_mod(line, params);
    }
}

static int parse_ipv4(const char *s, uint32_t *out) {
    uint32_t parts[4] = { 0, 0, 0, 0 };
    for (int i = 0; i < 4; i++) {
        if (*s < '0' || *s > '9') return 0;
        uint32_t v = 0;
        while (*s >= '0' && *s <= '9') {
            v = v * 10U + (uint32_t)(*s - '0');
            if (v > 255) return 0;
            s++;
        }
        parts[i] = v;
        if (i < 3) {
            if (*s != '.') return 0;
            s++;
        }
    }
    if (*s != '\0') return 0;
    *out = parts[0] | (parts[1] << 8) | (parts[2] << 16) | (parts[3] << 24);
    return 1;
}

static int parse_hex16(const char *s, uint8_t out[16]) {
    for (int i = 0; i < 16; i++) {
        uint8_t v = 0;
        for (int j = 0; j < 2; j++) {
            char c = s[i * 2 + j];
            v <<= 4;
            if (c >= '0' && c <= '9') v |= (uint8_t)(c - '0');
            else if (c >= 'a' && c <= 'f') v |= (uint8_t)(c - 'a' + 10);
            else if (c >= 'A' && c <= 'F') v |= (uint8_t)(c - 'A' + 10);
            else return 0;
        }
        out[i] = v;
    }
    return 1;
}

static void setup_eth0(const char *ip4_s, const char *mask4_s, const char *gw4_s,
                       const char *ip6_s, const char *gw6_s) {
    uint32_t ip4 = 0, mask4 = 0, gw4 = 0;
    if (!parse_ipv4(ip4_s, &ip4) || !parse_ipv4(mask4_s, &mask4)) return;
    int has_gw4 = gw4_s && *gw4_s && parse_ipv4(gw4_s, &gw4);

    long s = sc6(SYS_socket, AF_INET, SOCK_DGRAM, 0, 0, 0, 0);
    if (s < 0) return;

    struct ifreq_min ifr;
    int ready = 0;
    for (int tries = 0; tries < 50; tries++) {
        mzero(&ifr, sizeof(ifr));
        mcpy(ifr.ifr_name, "eth0", 5);
        if (sc6(SYS_ioctl, s, SIOCGIFFLAGS, (long)&ifr, 0, 0, 0) == 0) {
            ready = 1;
            break;
        }
        struct timespec_min ts = { 0, 20000000L };
        sc6(SYS_nanosleep, (long)&ts, 0, 0, 0, 0, 0);
    }
    if (!ready) {
        pstr("sandbox-vm-init: eth0 not found\n");
        sc6(SYS_close, s, 0, 0, 0, 0, 0);
        return;
    }

    mzero(&ifr, sizeof(ifr));
    mcpy(ifr.ifr_name, "eth0", 5);
    ifr.ifr_ifru.addr.sin_family = AF_INET;
    ifr.ifr_ifru.addr.sin_addr = ip4;
    sc6(SYS_ioctl, s, SIOCSIFADDR, (long)&ifr, 0, 0, 0);

    mzero(&ifr, sizeof(ifr));
    mcpy(ifr.ifr_name, "eth0", 5);
    ifr.ifr_ifru.addr.sin_family = AF_INET;
    ifr.ifr_ifru.addr.sin_addr = mask4;
    sc6(SYS_ioctl, s, SIOCSIFNETMASK, (long)&ifr, 0, 0, 0);

    mzero(&ifr, sizeof(ifr));
    mcpy(ifr.ifr_name, "eth0", 5);
    ifr.ifr_ifru.flags = IFF_UP | IFF_RUNNING;
    sc6(SYS_ioctl, s, SIOCSIFFLAGS, (long)&ifr, 0, 0, 0);

    if (has_gw4) {
        struct rtentry_min rt;
        mzero(&rt, sizeof(rt));
        rt.rt_dst.sin_family = AF_INET;
        rt.rt_genmask.sin_family = AF_INET;
        rt.rt_gateway.sin_family = AF_INET;
        rt.rt_gateway.sin_addr = gw4;
        rt.rt_flags = RTF_UP | RTF_GATEWAY;
        rt.rt_dev = "eth0";
        sc6(SYS_ioctl, s, SIOCADDRT, (long)&rt, 0, 0, 0);
    }

    int ifindex = 0;
    mzero(&ifr, sizeof(ifr));
    mcpy(ifr.ifr_name, "eth0", 5);
    if (sc6(SYS_ioctl, s, SIOCGIFINDEX, (long)&ifr, 0, 0, 0) == 0) {
        ifindex = ifr.ifr_ifru.ifindex;
    }
    sc6(SYS_close, s, 0, 0, 0, 0, 0);

    if (ifindex > 0 && ip6_s && slen(ip6_s) >= 34 && ip6_s[32] == '/') {
        long s6 = sc6(SYS_socket, AF_INET6, SOCK_DGRAM, 0, 0, 0, 0);
        if (s6 >= 0) {
            struct in6_ifreq_min ifr6;
            mzero(&ifr6, sizeof(ifr6));
            if (parse_hex16(ip6_s, ifr6.ifr6_addr)) {
                ifr6.ifr6_prefixlen = parse_u32(ip6_s + 33);
                ifr6.ifr6_ifindex = ifindex;
                sc6(SYS_ioctl, s6, SIOCSIFADDR, (long)&ifr6, 0, 0, 0);
            }
            if (gw6_s && slen(gw6_s) == 32) {
                struct in6_rtmsg_min rt6;
                mzero(&rt6, sizeof(rt6));
                if (parse_hex16(gw6_s, rt6.rtmsg_gateway)) {
                    rt6.rtmsg_metric = 1;
                    rt6.rtmsg_flags = RTF_UP | RTF_GATEWAY;
                    rt6.rtmsg_ifindex = ifindex;
                    sc6(SYS_ioctl, s6, SIOCADDRT, (long)&rt6, 0, 0, 0);
                }
            }
            sc6(SYS_close, s6, 0, 0, 0, 0, 0);
        }
    }
}

static void setup_loopback(void) {
    long s = sc6(SYS_socket, AF_INET, SOCK_DGRAM, 0, 0, 0, 0);
    if (s < 0) return;

    struct ifreq_min ifr;
    mzero(&ifr, sizeof(ifr));
    mcpy(ifr.ifr_name, "lo", 3);
    ifr.ifr_ifru.addr.sin_family = AF_INET;
    /* 127.0.0.1 in network byte order */
    ifr.ifr_ifru.addr.sin_addr = 0x0100007fU;
    sc6(SYS_ioctl, s, SIOCSIFADDR, (long)&ifr, 0, 0, 0);

    mzero(&ifr, sizeof(ifr));
    mcpy(ifr.ifr_name, "lo", 3);
    ifr.ifr_ifru.addr.sin_family = AF_INET;
    /* 255.0.0.0 in network byte order */
    ifr.ifr_ifru.addr.sin_addr = 0x000000ffU;
    sc6(SYS_ioctl, s, SIOCSIFNETMASK, (long)&ifr, 0, 0, 0);

    mzero(&ifr, sizeof(ifr));
    mcpy(ifr.ifr_name, "lo", 3);
    ifr.ifr_ifru.flags = IFF_UP;
    sc6(SYS_ioctl, s, SIOCSIFFLAGS, (long)&ifr, 0, 0, 0);

    sc6(SYS_close, s, 0, 0, 0, 0, 0);
}

/*
 * Walk target beneath root component-by-component with O_NOFOLLOW | O_DIRECTORY
 * so guest-planted symlinks inside RW shares can never redirect mkdir/mount.
 * When want_file is non-zero, creates/verifies a non-symlink, non-directory
 * leaf file instead of a directory.
 */
static long ensure_target_nofollow(const char *root, const char *target, int want_file) {
    if (!target || target[0] != '/') return -EINVAL;
    long dirfd = sc6(SYS_open, (long)root, O_RDONLY | O_DIRECTORY | O_CLOEXEC, 0, 0, 0, 0);
    if (dirfd < 0) return dirfd;

    const char *p = target;
    while (*p == '/') p++;
    if (!*p) {
        sc6(SYS_close, dirfd, 0, 0, 0, 0, 0);
        return want_file ? -EISDIR : 0;
    }

    char comp[256];
    while (*p) {
        const char *start = p;
        while (*p && *p != '/') p++;
        size_t len = (size_t)(p - start);
        while (*p == '/') p++;
        int is_last = (*p == '\0');

        if (len == 0 || len >= sizeof(comp) ||
            (len == 1 && start[0] == '.') ||
            (len == 2 && start[0] == '.' && start[1] == '.')) {
            sc6(SYS_close, dirfd, 0, 0, 0, 0, 0);
            return -EINVAL;
        }
        mcpy(comp, start, len);
        comp[len] = '\0';

        if (is_last && want_file) {
            long dfd = sc6(SYS_openat, dirfd, (long)comp,
                           O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC, 0, 0, 0);
            if (dfd >= 0) {
                sc6(SYS_close, dfd, 0, 0, 0, 0, 0);
                sc6(SYS_close, dirfd, 0, 0, 0, 0, 0);
                return -EISDIR;
            }
            long ffd = sc6(SYS_openat, dirfd, (long)comp,
                           O_RDONLY | O_NONBLOCK | O_NOFOLLOW | O_CLOEXEC, 0, 0, 0);
            if (ffd == -ENOENT) {
                ffd = sc6(SYS_openat, dirfd, (long)comp,
                          O_RDONLY | O_CREAT | O_EXCL | O_NONBLOCK | O_NOFOLLOW | O_CLOEXEC, 0644, 0, 0);
            }
            sc6(SYS_close, dirfd, 0, 0, 0, 0, 0);
            if (ffd < 0) return ffd;
            sc6(SYS_close, ffd, 0, 0, 0, 0, 0);
            return 0;
        }

        sc6(SYS_mkdirat, dirfd, (long)comp, 0755, 0, 0, 0);
        long next = sc6(SYS_openat, dirfd, (long)comp,
                        O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC, 0, 0, 0);
        sc6(SYS_close, dirfd, 0, 0, 0, 0, 0);
        if (next < 0) return next;
        dirfd = next;
    }

    sc6(SYS_close, dirfd, 0, 0, 0, 0, 0);
    return 0;
}

static long connect_vsock(uint32_t port) {
    long fd = sc6(SYS_socket, AF_VSOCK, SOCK_STREAM, 0, 0, 0, 0);
    if (fd < 0) return fd;
    struct sockaddr_vm sa;
    mzero(&sa, sizeof(sa));
    sa.svm_family = AF_VSOCK;
    sa.svm_cid = VMADDR_CID_HOST;
    sa.svm_port = port;
    long rc = sc6(SYS_connect, fd, (long)&sa, sizeof(sa), 0, 0, 0);
    if (rc < 0) {
        sc6(SYS_close, fd, 0, 0, 0, 0, 0);
        return rc;
    }
    return fd;
}

static long read_line(long fd, char *buf, size_t cap) {
    size_t pos = 0;
    while (pos + 1 < cap) {
        char c = 0;
        long n = sc6(SYS_read, fd, (long)&c, 1, 0, 0, 0);
        if (n <= 0) break;
        buf[pos++] = c;
        if (c == '\n') break;
    }
    buf[pos] = '\0';
    return (long)pos;
}

static void drop_privileges(uint32_t uid, uint32_t gid) {
    if (uid == 0 && gid == 0) return;
    if (sc6(SYS_setgroups, 0, 0, 0, 0, 0, 0) < 0) {
        pstr("sandbox-vm-init: setgroups failed\n");
        sc6(SYS_exit, 126, 0, 0, 0, 0, 0);
    }
    if (sc6(SYS_setresgid, gid, gid, gid, 0, 0, 0) < 0) {
        pstr("sandbox-vm-init: setresgid failed\n");
        sc6(SYS_exit, 126, 0, 0, 0, 0, 0);
    }
    if (sc6(SYS_setresuid, uid, uid, uid, 0, 0, 0) < 0) {
        pstr("sandbox-vm-init: setresuid failed\n");
        sc6(SYS_exit, 126, 0, 0, 0, 0, 0);
    }
}

static void poweroff(void) {
    sc6(SYS_sync, 0, 0, 0, 0, 0, 0);
    sc6(SYS_reboot, LINUX_REBOOT_MAGIC1, LINUX_REBOOT_MAGIC2, LINUX_REBOOT_CMD_RESTART, 0, 0, 0);
    sc6(SYS_exit, 0, 0, 0, 0, 0, 0);
}

#define MAX_MOUNTS 128
#define MAX_ARGS   512
#define MAX_ENVS   512

static char manifest_buf[131072];
static const char *rw_mount_targets[MAX_MOUNTS];
static size_t n_rw_mounts = 0;

static void join_newroot(char *dst, size_t cap, const char *rel) {
    const char *prefix = "/newroot";
    size_t plen = 8;
    size_t rlen = slen(rel);
    if (plen + rlen + 1 >= cap) { dst[0] = 0; return; }
    mcpy(dst, prefix, plen);
    mcpy(dst + plen, rel, rlen + 1);
}

static int run_gpu_probe(const char *probe_path, uint32_t uid, uint32_t gid,
                         char *out_buf, size_t out_cap) {
    int pfd[2];
    if (sc6(SYS_pipe, (long)pfd, 0, 0, 0, 0, 0) < 0) return -1;

    long pid = sc6(SYS_fork, 0, 0, 0, 0, 0, 0);
    if (pid < 0) {
        sc6(SYS_close, pfd[0], 0, 0, 0, 0, 0);
        sc6(SYS_close, pfd[1], 0, 0, 0, 0, 0);
        return -1;
    }
    if (pid == 0) {
        sc6(SYS_close, pfd[0], 0, 0, 0, 0, 0);
        sc6(SYS_dup2, pfd[1], 1, 0, 0, 0, 0);
        sc6(SYS_close, pfd[1], 0, 0, 0, 0, 0);
        drop_privileges(uid, gid);
        char *argv[2] = { (char *)probe_path, NULL };
        char *envp[4] = {
            "PATH=/usr/bin:/bin",
            "HOME=/tmp",
            "XDG_CACHE_HOME=/tmp/gpu-probe-cache",
            NULL
        };
        sc6(SYS_execve, (long)probe_path, (long)argv, (long)envp, 0, 0, 0);
        sc6(SYS_exit, 127, 0, 0, 0, 0, 0);
    }
    sc6(SYS_close, pfd[1], 0, 0, 0, 0, 0);
    size_t total = 0;
    while (total + 1 < out_cap) {
        long n = sc6(SYS_read, pfd[0], (long)(out_buf + total), (long)(out_cap - 1 - total), 0, 0, 0);
        if (n <= 0) break;
        total += (size_t)n;
    }
    out_buf[total] = '\0';
    sc6(SYS_close, pfd[0], 0, 0, 0, 0, 0);

    int st = 0;
    sc6(SYS_wait4, pid, (long)&st, 0, 0, 0, 0);
    return ((st & 0x7f) == 0 && ((st >> 8) & 0xff) == 0) ? 0 : -1;
}

void _start(void) {
    sc6(SYS_mount, (long)"devtmpfs", (long)"/dev", (long)"devtmpfs", 0, 0, 0);
    sc6(SYS_mount, (long)"proc", (long)"/proc", (long)"proc", 0, 0, 0);
    sc6(SYS_mount, (long)"sysfs", (long)"/sys", (long)"sysfs", 0, 0, 0);

    load_modules();

    long rc = sc6(SYS_mount, (long)"/dev/root", (long)"/newroot", (long)"virtiofs", MS_RDONLY, 0, 0);
    if (rc < 0) {
        pstr("sandbox-vm-init: mount /dev/root failed: "); pnum(rc); pstr("\n");
        poweroff();
    }

    /* Move virtual filesystems into /newroot before applying manifest mounts
     * so tmpfs=/dev/shm mounts onto devtmpfs instead of RO /newroot/dev. */
    sc6(SYS_mount, (long)"/dev", (long)"/newroot/dev", 0, MS_MOVE, 0, 0);
    sc6(SYS_mount, (long)"/proc", (long)"/newroot/proc", 0, MS_MOVE, 0, 0);
    sc6(SYS_mount, (long)"/sys", (long)"/newroot/sys", 0, MS_MOVE, 0, 0);

    long mn = read_file_exact("/newroot/etc/sandbox-vm-manifest", manifest_buf, sizeof(manifest_buf));
    if (mn == -EOVERFLOW) {
        pstr("sandbox-vm-init: manifest exceeds buffer size\n");
        poweroff();
    }
    if (mn <= 0) {
        pstr("sandbox-vm-init: missing /newroot/etc/sandbox-vm-manifest\n");
        poweroff();
    }

    uint32_t uid = 1000, gid = 1000;
    uint32_t ctrl_port = 0;
    const char *gpu_probe = NULL;
    const char *workdir = "/";
    const char *exec_path = NULL;
    const char *net_ip4 = NULL;
    const char *net_mask4 = NULL;
    const char *net_gw4 = NULL;
    const char *net_ip6 = NULL;
    const char *net_gw6 = NULL;
    int rw_hub_mounted = 0;
    char *g_argv[MAX_ARGS];
    size_t n_args = 0;
    char *g_envp[MAX_ENVS];
    size_t n_envs = 0;

    char *p = manifest_buf;
    char *end = manifest_buf + mn;
    while (p < end) {
        char *line = p;
        while (p < end && *p != '\0') p++;
        if (p < end) p++;
        if (!*line || line[0] == '#') continue;

        if (starts_with(line, "mount_ro=") || starts_with(line, "mount_rw=")) {
            int ro = line[6] == 'r' && line[7] == 'o';
            char *spec = line + 9;
            char *colon = spec;
            while (*colon && *colon != ':') colon++;
            if (*colon != ':') {
                pstr("sandbox-vm-init: malformed mount entry\n");
                poweroff();
            }
            *colon = '\0';
            const char *tag = spec;
            const char *target = colon + 1;
            char full[512];
            join_newroot(full, sizeof(full), target);
            if (!full[0]) {
                pstr("sandbox-vm-init: mount target path too long: "); pstr(target); pstr("\n");
                poweroff();
            }
            long trc = ensure_target_nofollow("/newroot", target, 0);
            if (trc < 0) {
                pstr("sandbox-vm-init: unsafe mount target "); pstr(target);
                pstr(" ("); pnum(trc); pstr(")\n");
                poweroff();
            }
            unsigned long mflags = MS_NODEV | MS_NOSUID | (ro ? MS_RDONLY : 0);
            long mrc = sc6(SYS_mount, (long)tag, (long)full, (long)"virtiofs", (long)mflags, 0, 0);
            if (mrc < 0) {
                pstr("sandbox-vm-init: mount virtiofs "); pstr(tag); pstr(" -> "); pstr(target);
                pstr(" failed: "); pnum(mrc); pstr("\n");
                poweroff();
            }
            if (!ro && n_rw_mounts < MAX_MOUNTS) {
                rw_mount_targets[n_rw_mounts++] = target;
            }
        } else if (starts_with(line, "mount_rw_hub=")) {
            const char *tag = line + 13;
            sc6(SYS_mkdir, (long)"/mnt_rw", 0755, 0, 0, 0, 0);
            long mrc = sc6(SYS_mount, (long)tag, (long)"/mnt_rw", (long)"virtiofs",
                           MS_NODEV | MS_NOSUID, 0, 0);
            if (mrc < 0) {
                pstr("sandbox-vm-init: mount virtiofs hub "); pstr(tag);
                pstr(" failed: "); pnum(mrc); pstr("\n");
                poweroff();
            }
            rw_hub_mounted = 1;
        } else if (starts_with(line, "bind_rw=")) {
            if (!rw_hub_mounted) {
                pstr("sandbox-vm-init: bind_rw without active rw hub\n");
                poweroff();
            }
            char *spec = line + 8;
            char *colon = spec;
            while (*colon && *colon != ':') colon++;
            if (*colon != ':') {
                pstr("sandbox-vm-init: malformed bind_rw entry\n");
                poweroff();
            }
            *colon = '\0';
            const char *sub = spec;
            const char *target = colon + 1;
            char src[512];
            size_t sl = slen(sub);
            if (sl == 0 || 8 + sl + 1 >= sizeof(src)) {
                pstr("sandbox-vm-init: bind_rw source path overflow: "); pstr(sub); pstr("\n");
                poweroff();
            }
            mcpy(src, "/mnt_rw/", 8);
            mcpy(src + 8, sub, sl + 1);
            char dst[512];
            join_newroot(dst, sizeof(dst), target);
            if (!dst[0]) {
                pstr("sandbox-vm-init: bind_rw target path too long: "); pstr(target); pstr("\n");
                poweroff();
            }
            long trc = ensure_target_nofollow("/newroot", target, 0);
            if (trc < 0) {
                pstr("sandbox-vm-init: unsafe bind_rw target "); pstr(target);
                pstr(" ("); pnum(trc); pstr(")\n");
                poweroff();
            }
            long mrc = sc6(SYS_mount, (long)src, (long)dst, 0, MS_BIND, 0, 0);
            if (mrc < 0) {
                pstr("sandbox-vm-init: bind_rw "); pstr(sub); pstr(" -> "); pstr(target);
                pstr(" failed: "); pnum(mrc); pstr("\n");
                poweroff();
            }
            if (n_rw_mounts < MAX_MOUNTS) {
                rw_mount_targets[n_rw_mounts++] = target;
            }
        } else if (starts_with(line, "bind_ro=")) {
            /* Detach /mnt_rw before processing any RO binds so no symlink inside
             * an RW share can ever resolve into /mnt_rw. */
            if (rw_hub_mounted) {
                sc6(SYS_umount2, (long)"/mnt_rw", MNT_DETACH, 0, 0, 0, 0);
                rw_hub_mounted = 0;
            }
            char *spec = line + 8;
            char *colon = spec;
            while (*colon && *colon != ':') colon++;
            if (*colon != ':') {
                pstr("sandbox-vm-init: malformed bind_ro entry\n");
                poweroff();
            }
            *colon = '\0';
            const char *src_rel = spec;
            const char *target = colon + 1;
            char src[512];
            char dst[512];
            join_newroot(src, sizeof(src), src_rel);
            join_newroot(dst, sizeof(dst), target);
            if (!src[0] || !dst[0]) {
                pstr("sandbox-vm-init: bind_ro path too long\n");
                poweroff();
            }
            int want_file = 0;
            long sfd = sc6(SYS_open, (long)src, O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC, 0, 0, 0, 0);
            if (sfd >= 0) {
                sc6(SYS_close, sfd, 0, 0, 0, 0, 0);
                want_file = 0;
            } else if (sfd == -ENOTDIR) {
                long ffd = sc6(SYS_open, (long)src, O_RDONLY | O_NOFOLLOW | O_CLOEXEC, 0, 0, 0, 0);
                if (ffd < 0) {
                    pstr("sandbox-vm-init: bind_ro source unreadable "); pstr(src_rel);
                    pstr(" ("); pnum(ffd); pstr(")\n");
                    poweroff();
                }
                sc6(SYS_close, ffd, 0, 0, 0, 0, 0);
                want_file = 1;
            } else {
                pstr("sandbox-vm-init: bind_ro source invalid "); pstr(src_rel);
                pstr(" ("); pnum(sfd); pstr(")\n");
                poweroff();
            }
            long trc = ensure_target_nofollow("/newroot", target, want_file);
            if (trc < 0) {
                pstr("sandbox-vm-init: unsafe bind_ro target "); pstr(target);
                pstr(" ("); pnum(trc); pstr(")\n");
                poweroff();
            }
            long mrc = sc6(SYS_mount, (long)src, (long)dst, 0, MS_BIND | MS_RDONLY, 0, 0);
            if (mrc < 0) {
                pstr("sandbox-vm-init: bind_ro "); pstr(src_rel); pstr(" -> "); pstr(target);
                pstr(" failed: "); pnum(mrc); pstr("\n");
                poweroff();
            }
            long rrc = sc6(SYS_mount, 0, (long)dst, 0,
                           MS_REMOUNT | MS_BIND | MS_RDONLY | MS_NODEV | MS_NOSUID, 0, 0);
            if (rrc < 0) {
                pstr("sandbox-vm-init: bind_ro remount "); pstr(target);
                pstr(" failed: "); pnum(rrc); pstr("\n");
                poweroff();
            }
        } else if (starts_with(line, "tmpfs=")) {
            char *spec = line + 6;
            char *colon = spec;
            while (*colon && *colon != ':') colon++;
            const char *opts = "";
            if (*colon == ':') {
                *colon = '\0';
                opts = colon + 1;
            }
            char full[512];
            join_newroot(full, sizeof(full), spec);
            if (!full[0]) {
                pstr("sandbox-vm-init: tmpfs path too long: "); pstr(spec); pstr("\n");
                poweroff();
            }
            long trc = ensure_target_nofollow("/newroot", spec, 0);
            if (trc < 0) {
                pstr("sandbox-vm-init: unsafe tmpfs target "); pstr(spec);
                pstr(" ("); pnum(trc); pstr(")\n");
                poweroff();
            }
            long mrc = sc6(SYS_mount, (long)"tmpfs", (long)full, (long)"tmpfs",
                           MS_NODEV | MS_NOSUID, (long)opts, 0);
            if (mrc < 0) {
                pstr("sandbox-vm-init: tmpfs mount "); pstr(spec);
                pstr(" failed: "); pnum(mrc); pstr("\n");
                poweroff();
            }
        } else if (starts_with(line, "uid=")) {
            uid = parse_u32(line + 4);
        } else if (starts_with(line, "gid=")) {
            gid = parse_u32(line + 4);
        } else if (starts_with(line, "ctrl_port=")) {
            ctrl_port = parse_u32(line + 10);
        } else if (starts_with(line, "gpu_probe=")) {
            gpu_probe = line + 10;
        } else if (starts_with(line, "net_ip4=")) {
            net_ip4 = line + 8;
        } else if (starts_with(line, "net_mask4=")) {
            net_mask4 = line + 10;
        } else if (starts_with(line, "net_gw4=")) {
            net_gw4 = line + 8;
        } else if (starts_with(line, "net_ip6=")) {
            net_ip6 = line + 8;
        } else if (starts_with(line, "net_gw6=")) {
            net_gw6 = line + 8;
        } else if (starts_with(line, "workdir=")) {
            workdir = line + 8;
        } else if (starts_with(line, "exec=")) {
            exec_path = line + 5;
            if (n_args == 0) g_argv[n_args++] = line + 5;
        } else if (starts_with(line, "arg=")) {
            if (n_args + 1 >= MAX_ARGS) {
                pstr("sandbox-vm-init: too many arg= entries in manifest\n");
                poweroff();
            }
            g_argv[n_args++] = line + 4;
        } else if (starts_with(line, "env=")) {
            if (n_envs + 1 >= MAX_ENVS) {
                pstr("sandbox-vm-init: too many env= entries in manifest\n");
                poweroff();
            }
            g_envp[n_envs++] = line + 4;
        }
    }
    g_argv[n_args] = NULL;
    g_envp[n_envs] = NULL;

    if (rw_hub_mounted) {
        sc6(SYS_umount2, (long)"/mnt_rw", MNT_DETACH, 0, 0, 0, 0);
    }

    /* Chroot into /newroot. */
    if (sc6(SYS_chdir, (long)"/newroot", 0, 0, 0, 0, 0) < 0 ||
        sc6(SYS_chroot, (long)".", 0, 0, 0, 0, 0) < 0 ||
        sc6(SYS_chdir, (long)"/", 0, 0, 0, 0, 0) < 0) {
        pstr("sandbox-vm-init: chroot failed\n");
        poweroff();
    }

    /* Disable core dumps and raise NOFILE for Proton/Wine/Xwayland. */
    struct rlimit_u64 core_zero = { 0, 0 };
    sc6(SYS_setrlimit, RLIMIT_CORE, (long)&core_zero, 0, 0, 0, 0);
    struct rlimit_u64 nofile_hi = { 524288, 524288 };
    if (sc6(SYS_setrlimit, RLIMIT_NOFILE, (long)&nofile_hi, 0, 0, 0, 0) < 0) {
        struct rlimit_u64 nofile_med = { 65536, 65536 };
        sc6(SYS_setrlimit, RLIMIT_NOFILE, (long)&nofile_med, 0, 0, 0, 0);
    }

    /* Grant unprivileged guest user access to /dev/dri/renderD128 and /dev/ntsync,
     * mount devpts for PTY sessions (sandbox-attach), and pre-create /tmp/.X11-unix. */
    sc6(SYS_mkdir, (long)"/dev/pts", 0755, 0, 0, 0, 0);
    sc6(SYS_mount, (long)"devpts", (long)"/dev/pts", (long)"devpts",
        MS_NOSUID | MS_NOEXEC, (long)"mode=0620,ptmxmode=0666", 0);
    sc6(SYS_chmod, (long)"/dev/ptmx", 0666, 0, 0, 0, 0);
    sc6(SYS_chmod, (long)"/dev/dri/renderD128", 0666, 0, 0, 0, 0);
    sc6(SYS_chmod, (long)"/dev/ntsync", 0666, 0, 0, 0, 0);
    sc6(SYS_chmod, (long)"/tmp", 01777, 0, 0, 0, 0);
    sc6(SYS_mkdir, (long)"/tmp/.X11-unix", 01777, 0, 0, 0, 0);
    sc6(SYS_chmod, (long)"/tmp/.X11-unix", 01777, 0, 0, 0, 0);
    sc6(SYS_chmod, (long)"/dev/shm", 01777, 0, 0, 0, 0);

    setup_loopback();
    if (net_ip4 && net_mask4) {
        setup_eth0(net_ip4, net_mask4, net_gw4, net_ip6, net_gw6);
    }

    long ctrl_fd = -1;
    if (ctrl_port > 0) {
        ctrl_fd = connect_vsock(ctrl_port);
        if (ctrl_fd < 0) {
            pstr("sandbox-vm-init: vsock control connect failed: "); pnum(ctrl_fd); pstr("\n");
            poweroff();
        }
    }

    /* Positive GPU/render-server readiness handshake before releasing workload. */
    if (gpu_probe && *gpu_probe) {
        char probe_out[512];
        if (run_gpu_probe(gpu_probe, uid, gid, probe_out, sizeof(probe_out)) != 0 ||
            !starts_with(probe_out, "GPU_READY ")) {
            pstr("sandbox-vm-init: GPU readiness probe failed\n");
            if (ctrl_fd >= 0) {
                write_all(ctrl_fd, "GPU_FAIL\n", 9);
                sc6(SYS_close, ctrl_fd, 0, 0, 0, 0, 0);
            }
            poweroff();
        }
        if (ctrl_fd >= 0) {
            write_all(ctrl_fd, probe_out, slen(probe_out));
            char reply[64];
            long rn = read_line(ctrl_fd, reply, sizeof(reply));
            if (rn <= 0 || !starts_with(reply, "PROCEED")) {
                pstr("sandbox-vm-init: supervisor denied startup after GPU probe\n");
                sc6(SYS_close, ctrl_fd, 0, 0, 0, 0, 0);
                poweroff();
            }
        }
    } else if (ctrl_fd >= 0) {
        write_all(ctrl_fd, "BOOT_READY\n", 11);
        char reply[64];
        long rn = read_line(ctrl_fd, reply, sizeof(reply));
        if (rn <= 0 || !starts_with(reply, "PROCEED")) {
            pstr("sandbox-vm-init: supervisor denied startup\n");
            sc6(SYS_close, ctrl_fd, 0, 0, 0, 0, 0);
            poweroff();
        }
    }

    int exit_code = 127;
    if (exec_path && *exec_path) {
        long wpid = sc6(SYS_fork, 0, 0, 0, 0, 0, 0);
        if (wpid == 0) {
            if (ctrl_fd >= 0) sc6(SYS_close, ctrl_fd, 0, 0, 0, 0, 0);
            drop_privileges(uid, gid);
            sc6(SYS_chdir, (long)workdir, 0, 0, 0, 0, 0);
            long erc = sc6(SYS_execve, (long)exec_path, (long)g_argv, (long)g_envp, 0, 0, 0);
            pstr("sandbox-vm-init: execve failed "); pstr(exec_path); pstr(" "); pnum(erc); pstr("\n");
            sc6(SYS_exit, 127, 0, 0, 0, 0, 0);
        } else if (wpid > 0) {
            /* Reap all children as PID 1 until our workload exits. */
            for (;;) {
                int st = 0;
                long r = sc6(SYS_wait4, -1, (long)&st, 0, 0, 0, 0);
                if (r < 0) break;
                if (r == wpid) {
                    if ((st & 0x7f) == 0) {
                        exit_code = (st >> 8) & 0xff;
                    } else {
                        exit_code = 128 + (st & 0x7f);
                    }
                    break;
                }
            }
        }
    } else {
        exit_code = 0;
    }

    /* Whatever is left of the game, which could otherwise go on for as long
     * as the sync below takes, and draw that out by writing. Every process is
     * PID 1's child by the time it is gone; its files are closed then. */
    sc6(SYS_kill, -1, 9 /* SIGKILL */, 0, 0, 0, 0);
    for (int waits = 0; waits < 200; ) {
        long r = sc6(SYS_wait4, -1, 0, 1 /* WNOHANG */, 0, 0, 0);
        if (r < 0) break;
        if (r > 0) continue;
        struct timespec_min ts = { 0, 10000000L };
        sc6(SYS_nanosleep, (long)&ts, 0, 0, 0, 0, 0);
        waits++;
    }

    if (ctrl_fd >= 0) {
        char msg[32];
        mcpy(msg, "EXIT ", 5);
        int tmp = exit_code;
        char digits[16];
        int di = 0;
        if (tmp == 0) digits[di++] = '0';
        while (tmp > 0 && di < 15) { digits[di++] = (char)('0' + (tmp % 10)); tmp /= 10; }
        size_t pos = 5;
        while (di > 0) msg[pos++] = digits[--di];
        msg[pos++] = '\n';
        write_all(ctrl_fd, msg, pos);
        sc6(SYS_close, ctrl_fd, 0, 0, 0, 0, 0);
    }

    sc6(SYS_sync, 0, 0, 0, 0, 0, 0);
    for (size_t i = 0; i < n_rw_mounts; i++) {
        sc6(SYS_umount2, (long)rw_mount_targets[i], MNT_DETACH, 0, 0, 0, 0);
    }
    poweroff();
}
