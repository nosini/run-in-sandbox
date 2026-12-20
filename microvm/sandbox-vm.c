/*
 * sandbox-vm — Minimal KVM microVM runner for run-in-sandbox using libkrun.
 *
 * Enforces:
 *   - Explicit TSI disablement (krun_disable_implicit_vsock + krun_add_vsock(0))
 *     with only explicitly allowlisted vsock ports.
 *   - Host-enforced read-only virtiofs root and explicit ro/rw shares.
 *   - Venus-only virtio-gpu flags with VIRGLRENDERER_USE_ASYNC_FENCE_CB and a
 *     mandatory externally-spawned render server fd (krun_set_gpu_render_server_fd).
 *   - External host kernel + cached initramfs (KRUN_KERNEL_FORMAT_IMAGE_GZ).
 */
#define _GNU_SOURCE
#include <errno.h>
#include <libkrun.h>
#include <limits.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/resource.h>
#include <sys/stat.h>
#include <sys/utsname.h>
#include <unistd.h>

#define MAX_SHARES 64
#define MAX_VSOCK_PORTS 16

struct share_spec {
    char *tag;
    char *path;
    bool read_only;
};

struct vsock_spec {
    uint32_t port;
    char *path;
    bool listen;
};

static bool parse_mac(const char *s, uint8_t mac[6]) {
    if (!s || strlen(s) != 17) return false;
    for (int i = 0; i < 6; i++) {
        if (i > 0 && s[i * 3 - 1] != ':') return false;
        unsigned int val = 0;
        for (int j = 0; j < 2; j++) {
            char c = s[i * 3 + j];
            val <<= 4;
            if (c >= '0' && c <= '9') val |= (unsigned int)(c - '0');
            else if (c >= 'a' && c <= 'f') val |= (unsigned int)(c - 'a' + 10);
            else if (c >= 'A' && c <= 'F') val |= (unsigned int)(c - 'A' + 10);
            else return false;
        }
        mac[i] = (uint8_t)val;
    }
    return true;
}

static void die_krun(const char *what, int32_t rc) {
    int err = rc < 0 ? -rc : rc;
    fprintf(stderr, "sandbox-vm: %s failed: %d (%s)\n", what, rc, strerror(err));
    exit(1);
}

static void usage(void) {
    fprintf(stderr,
        "Usage: sandbox-vm --root DIR --initramfs FILE [options]\n"
        "  --kernel FILE           Host kernel bzImage (default: /usr/lib/modules/$(uname -r)/vmlinuz)\n"
        "  --initramfs FILE        Cached microVM initramfs (.cpio.gz)\n"
        "  --cmdline STR           Kernel cmdline (default: console=ttyS0 rdinit=/init quiet reboot=k panic=1)\n"
        "  --vcpus N               Guest vCPU count (default: 2)\n"
        "  --ram-mib N             Guest RAM in MiB (default: 2048)\n"
        "  --root DIR              Read-only synthetic guest root (virtiofs /dev/root)\n"
        "  --share-ro TAG:PATH     Read-only virtiofs share (repeatable)\n"
        "  --share-rw TAG:PATH     Read-write virtiofs share (repeatable)\n"
        "  --gpu-shm-mib N         Enable Venus-only virtio-gpu with N MiB host-visible window\n"
        "  --render-server-fd FD   Required with --gpu-shm-mib: external virgl_render_server fd\n"
        "  --vsock-port PORT:PATH   Guest-to-host vsock port backed by Unix socket (repeatable)\n"
        "  --vsock-listen PORT:PATH Host-to-guest vsock listener socket created by libkrun (repeatable)\n"
        "  --net-fd FD:MAC          Enable virtio-net over connected unixstream FD (e.g. passt --fd)\n"
        "  --log-level N            libkrun log level 0..5 (default: 2)\n");
    exit(2);
}

static uint64_t parse_u64(const char *s, const char *name) {
    if (!s || s[0] < '0' || s[0] > '9') {
        fprintf(stderr, "sandbox-vm: invalid %s: %s\n", name, s ? s : "(null)");
        exit(2);
    }
    errno = 0;
    char *end = NULL;
    unsigned long long val = strtoull(s, &end, 10);
    if (errno != 0 || !end || *end != '\0') {
        fprintf(stderr, "sandbox-vm: invalid %s: %s\n", name, s);
        exit(2);
    }
    return (uint64_t)val;
}

static void parse_colon_pair(const char *arg, char **left, char **right, const char *opt) {
    const char *colon = strchr(arg, ':');
    if (!colon || colon == arg || colon[1] == '\0') {
        fprintf(stderr, "sandbox-vm: %s expects A:B, got '%s'\n", opt, arg);
        exit(2);
    }
    *left = strndup(arg, (size_t)(colon - arg));
    *right = strdup(colon + 1);
    if (!*left || !*right) {
        perror("sandbox-vm: strdup");
        exit(1);
    }
}

int main(int argc, char **argv) {
    const char *kernel_path = NULL;
    const char *initramfs_path = NULL;
    const char *cmdline = "console=ttyS0 rdinit=/init quiet reboot=k panic=1";
    const char *root_path = NULL;
    uint32_t vcpus = 2;
    uint32_t ram_mib = 2048;
    uint64_t gpu_shm_mib = 0;
    int render_server_fd = -1;
    int net_fd = -1;
    uint8_t net_mac[6] = { 0 };
    uint32_t log_level = 2;

    struct share_spec shares[MAX_SHARES];
    size_t n_shares = 0;
    struct vsock_spec vsocks[MAX_VSOCK_PORTS];
    size_t n_vsocks = 0;

    for (int i = 1; i < argc; i++) {
        if (strcmp(argv[i], "--kernel") == 0 && i + 1 < argc) {
            kernel_path = argv[++i];
        } else if (strcmp(argv[i], "--initramfs") == 0 && i + 1 < argc) {
            initramfs_path = argv[++i];
        } else if (strcmp(argv[i], "--cmdline") == 0 && i + 1 < argc) {
            cmdline = argv[++i];
        } else if (strcmp(argv[i], "--vcpus") == 0 && i + 1 < argc) {
            uint64_t v = parse_u64(argv[++i], "--vcpus");
            if (v < 1 || v > 255) {
                fprintf(stderr, "sandbox-vm: --vcpus must be 1..255\n");
                return 2;
            }
            vcpus = (uint32_t)v;
        } else if (strcmp(argv[i], "--ram-mib") == 0 && i + 1 < argc) {
            uint64_t v = parse_u64(argv[++i], "--ram-mib");
            if (v < 128 || v > UINT32_MAX) {
                fprintf(stderr, "sandbox-vm: --ram-mib out of range\n");
                return 2;
            }
            ram_mib = (uint32_t)v;
        } else if (strcmp(argv[i], "--root") == 0 && i + 1 < argc) {
            root_path = argv[++i];
        } else if ((strcmp(argv[i], "--share-ro") == 0 || strcmp(argv[i], "--share-rw") == 0) && i + 1 < argc) {
            const char *opt = argv[i];
            bool ro = strcmp(opt, "--share-ro") == 0;
            if (n_shares >= MAX_SHARES) {
                fprintf(stderr, "sandbox-vm: too many shares (max %d)\n", MAX_SHARES);
                return 2;
            }
            parse_colon_pair(argv[++i], &shares[n_shares].tag, &shares[n_shares].path, opt);
            shares[n_shares].read_only = ro;
            n_shares++;
        } else if (strcmp(argv[i], "--gpu-shm-mib") == 0 && i + 1 < argc) {
            gpu_shm_mib = parse_u64(argv[++i], "--gpu-shm-mib");
            if (gpu_shm_mib < 64 || gpu_shm_mib > (1ULL << 24)) {
                fprintf(stderr, "sandbox-vm: --gpu-shm-mib must be 64..16777216\n");
                return 2;
            }
        } else if (strcmp(argv[i], "--render-server-fd") == 0 && i + 1 < argc) {
            uint64_t fd = parse_u64(argv[++i], "--render-server-fd");
            if (fd > INT_MAX) {
                fprintf(stderr, "sandbox-vm: invalid --render-server-fd\n");
                return 2;
            }
            render_server_fd = (int)fd;
        } else if ((strcmp(argv[i], "--vsock-port") == 0 ||
                    strcmp(argv[i], "--vsock-listen") == 0) && i + 1 < argc) {
            const char *opt = argv[i];
            bool is_listen = strcmp(opt, "--vsock-listen") == 0;
            if (n_vsocks >= MAX_VSOCK_PORTS) {
                fprintf(stderr, "sandbox-vm: too many vsock ports (max %d)\n", MAX_VSOCK_PORTS);
                return 2;
            }
            char *pstr = NULL;
            char *path = NULL;
            parse_colon_pair(argv[++i], &pstr, &path, opt);
            uint64_t port = parse_u64(pstr, "vsock port");
            free(pstr);
            if (port == 0 || port > UINT32_MAX) {
                fprintf(stderr, "sandbox-vm: invalid vsock port\n");
                return 2;
            }
            vsocks[n_vsocks].port = (uint32_t)port;
            vsocks[n_vsocks].path = path;
            vsocks[n_vsocks].listen = is_listen;
            n_vsocks++;
        } else if (strcmp(argv[i], "--net-fd") == 0 && i + 1 < argc) {
            if (net_fd >= 0) {
                fprintf(stderr, "sandbox-vm: --net-fd may only be specified once\n");
                return 2;
            }
            char *fstr = NULL;
            char *mstr = NULL;
            parse_colon_pair(argv[++i], &fstr, &mstr, "--net-fd");
            uint64_t fd = parse_u64(fstr, "net fd");
            free(fstr);
            if (fd > INT_MAX || !parse_mac(mstr, net_mac)) {
                fprintf(stderr, "sandbox-vm: invalid --net-fd FD:MAC\n");
                free(mstr);
                return 2;
            }
            free(mstr);
            net_fd = (int)fd;
        } else if (strcmp(argv[i], "--log-level") == 0 && i + 1 < argc) {
            uint64_t l = parse_u64(argv[++i], "--log-level");
            if (l > 5) {
                fprintf(stderr, "sandbox-vm: --log-level must be 0..5\n");
                return 2;
            }
            log_level = (uint32_t)l;
        } else {
            usage();
        }
    }

    if (!root_path || !initramfs_path) {
        usage();
    }
    if (gpu_shm_mib > 0 && render_server_fd < 0) {
        fprintf(stderr, "sandbox-vm: --gpu-shm-mib requires --render-server-fd (external render server)\n");
        return 2;
    }
    if (gpu_shm_mib == 0 && render_server_fd >= 0) {
        fprintf(stderr, "sandbox-vm: --render-server-fd given without --gpu-shm-mib\n");
        return 2;
    }

    char default_kernel[PATH_MAX];
    if (!kernel_path) {
        struct utsname u;
        if (uname(&u) != 0) {
            perror("sandbox-vm: uname");
            return 1;
        }
        int n = snprintf(default_kernel, sizeof(default_kernel),
                         "/usr/lib/modules/%s/vmlinuz", u.release);
        if (n < 0 || (size_t)n >= sizeof(default_kernel)) {
            fprintf(stderr, "sandbox-vm: kernel path too long\n");
            return 1;
        }
        kernel_path = default_kernel;
    }

    struct stat st;
    if (stat(kernel_path, &st) != 0 || !S_ISREG(st.st_mode)) {
        fprintf(stderr, "sandbox-vm: kernel image not readable: %s (%s)\n",
                kernel_path, strerror(errno));
        return 1;
    }
    if (stat(initramfs_path, &st) != 0 || !S_ISREG(st.st_mode)) {
        fprintf(stderr, "sandbox-vm: initramfs not readable: %s (%s)\n",
                initramfs_path, strerror(errno));
        return 1;
    }

    /*
     * libkrun's embedded virtiofs server holds an O_PATH fd per cached guest
     * inode; the default 1024 soft limit runs out immediately under Xwayland,
     * Python, or Proton. Raise our soft limit up to the host hard limit.
     */
    struct rlimit rl;
    if (getrlimit(RLIMIT_NOFILE, &rl) == 0 && rl.rlim_cur < rl.rlim_max) {
        rlim_t target = rl.rlim_max;
        if (target == RLIM_INFINITY || target > 524288) target = 524288;
        if (target > rl.rlim_cur) {
            rl.rlim_cur = target;
            (void)setrlimit(RLIMIT_NOFILE, &rl);
        }
    }

    int32_t rc = krun_set_log_level(log_level);
    if (rc < 0) die_krun("krun_set_log_level", rc);

    int32_t ctx = krun_create_ctx();
    if (ctx < 0) die_krun("krun_create_ctx", ctx);

    rc = krun_set_vm_config((uint32_t)ctx, (uint8_t)vcpus, ram_mib);
    if (rc < 0) die_krun("krun_set_vm_config", rc);

    rc = krun_disable_implicit_console((uint32_t)ctx);
    if (rc < 0) die_krun("krun_disable_implicit_console", rc);

    int serial_in_fd = 0;
    int dummy_pipe[2] = { -1, -1 };
    if (!isatty(0)) {
        /*
         * libkrun's legacy serial epoll thread spams HANG_UP warnings when
         * stdin is a closed pipe or /dev/null. Feed it a silent open pipe
         * for non-interactive runs so stderr stays clean.
         */
        if (pipe(dummy_pipe) == 0) {
            serial_in_fd = dummy_pipe[0];
        }
    }
    rc = krun_add_serial_console_default((uint32_t)ctx, serial_in_fd, 1);
    if (rc < 0) die_krun("krun_add_serial_console_default", rc);

    /* Root filesystem is always host-enforced read-only. */
    rc = krun_add_virtiofs3((uint32_t)ctx, KRUN_FS_ROOT_TAG, root_path, 0, true);
    if (rc < 0) die_krun("krun_add_virtiofs3(root)", rc);

    for (size_t i = 0; i < n_shares; i++) {
        rc = krun_add_virtiofs3((uint32_t)ctx, shares[i].tag, shares[i].path, 0, shares[i].read_only);
        if (rc < 0) die_krun("krun_add_virtiofs3(share)", rc);
    }

    /* Always explicitly disable TSI networking (both offline and networked modes). */
    rc = krun_disable_implicit_vsock((uint32_t)ctx);
    if (rc < 0) die_krun("krun_disable_implicit_vsock", rc);

    rc = krun_add_vsock((uint32_t)ctx, 0);
    if (rc < 0) die_krun("krun_add_vsock(0)", rc);

    for (size_t i = 0; i < n_vsocks; i++) {
        rc = krun_add_vsock_port2((uint32_t)ctx, vsocks[i].port, vsocks[i].path, vsocks[i].listen);
        if (rc < 0) die_krun("krun_add_vsock_port2", rc);
    }

    if (net_fd >= 0) {
        rc = krun_add_net_unixstream((uint32_t)ctx, NULL, net_fd, net_mac,
                                     COMPAT_NET_FEATURES, 0);
        if (rc < 0) die_krun("krun_add_net_unixstream", rc);
    }

    if (gpu_shm_mib > 0) {
        /*
         * Venus-only flags: explicitly disable VirGL, omit DRM/EGL/GLX/GLES,
         * require async fence callbacks (Venus hangs without them), and bind
         * to our externally confined virgl_render_server fd.
         */
        uint32_t gpu_flags = VIRGLRENDERER_VENUS
                           | VIRGLRENDERER_NO_VIRGL
                           | VIRGLRENDERER_RENDER_SERVER
                           | VIRGLRENDERER_USE_EXTERNAL_BLOB
                           | VIRGLRENDERER_USE_ASYNC_FENCE_CB
                           | VIRGLRENDERER_THREAD_SYNC;
        uint64_t shm_bytes = gpu_shm_mib << 20;
        rc = krun_set_gpu_options2((uint32_t)ctx, gpu_flags, shm_bytes);
        if (rc < 0) die_krun("krun_set_gpu_options2", rc);

        rc = krun_set_gpu_render_server_fd((uint32_t)ctx, render_server_fd);
        if (rc < 0) die_krun("krun_set_gpu_render_server_fd", rc);
    }

    rc = krun_set_kernel((uint32_t)ctx, kernel_path, KRUN_KERNEL_FORMAT_IMAGE_GZ,
                         initramfs_path, cmdline);
    if (rc < 0) die_krun("krun_set_kernel", rc);

    rc = krun_start_enter((uint32_t)ctx);
    if (rc < 0) die_krun("krun_start_enter", rc);
    return 0;
}
