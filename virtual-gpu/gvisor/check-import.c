/* Receive descriptors from the local test fixture. Never open a device
 * in the guest. The fixture checks the bytes after this process exits. */
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <linux/dma-buf.h>
#include <poll.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <sys/socket.h>
#include <sys/uio.h>
#include <sys/un.h>
#include <sys/wait.h>
#include <unistd.h>

#define REQUIRE(test) do { \
    if (!(test)) { \
        fprintf(stderr, "%s failed (errno %d)\n", #test, errno); \
        exit(1); \
    } \
} while (0)

static int receive(int sock, char expected, int allow)
{
    char tag;
    struct iovec vec = {&tag, 1};
    union { struct cmsghdr align; char data[CMSG_SPACE(sizeof(int))]; } control;
    struct msghdr msg = {
        .msg_iov = &vec, .msg_iovlen = 1,
        .msg_control = control.data, .msg_controllen = sizeof(control),
    };
    REQUIRE(recvmsg(sock, &msg, 0) == 1 && tag == expected);
    struct cmsghdr *c = CMSG_FIRSTHDR(&msg);
    if (!allow) {
        REQUIRE(msg.msg_flags & MSG_CTRUNC);
        REQUIRE(!c || (c->cmsg_len == CMSG_LEN(0) && !CMSG_NXTHDR(&msg, c)));
        return -1;
    }
    REQUIRE(c && c->cmsg_level == SOL_SOCKET && c->cmsg_type == SCM_RIGHTS);
    REQUIRE(c->cmsg_len == CMSG_LEN(sizeof(int)) && !(msg.msg_flags & MSG_CTRUNC));
    int fd;
    memcpy(&fd, CMSG_DATA(c), sizeof(fd));
    return fd;
}

#define DENIED(test, error) do { errno = 0; REQUIRE((test) && errno == (error)); } while (0)

/* The fixture's timerfd blocks and never expires. It passes for an eventfd. A
 * reader stuck in the host kernel could not be killed. */
static void kill_reader(int fd)
{
    pid_t child = fork();
    REQUIRE(child >= 0);
    if (!child) {
        long value;
        _exit(read(fd, &value, sizeof(value)) != 0);
    }
    usleep(200000);
    int status;
    REQUIRE(waitpid(child, &status, WNOHANG) == 0);
    REQUIRE(kill(child, SIGKILL) == 0);
    pid_t done = 0;
    for (int i = 0; i < 40 && !done; ++i) {
        usleep(50000);
        done = waitpid(child, &status, WNOHANG);
    }
    REQUIRE(done == child && WIFSIGNALED(status) && WTERMSIG(status) == SIGKILL);
}

static void check_fork(volatile unsigned char *p)
{
    pid_t child = fork();
    REQUIRE(child >= 0);
    if (!child)
        _exit(p[0] == 42);
    int status;
    REQUIRE(waitpid(child, &status, 0) == child);
    REQUIRE(WIFSIGNALED(status) && WTERMSIG(status) == SIGSEGV);
}

/* Both sends are larger than the socket buffer, so they finish in parts. */
static void send_mapping(int sock, unsigned char *p, size_t len)
{
    REQUIRE(send(sock, p, len, 0) == (ssize_t)len);

    /* XCB sends a header and the pixels with writev on a non-blocking socket. */
    REQUIRE(fcntl(sock, F_SETFL, O_NONBLOCK) == 0);
    char header[] = "head";
    struct iovec vec[] = {{header, strlen(header)}, {p, len}};
    int blocked = 0;
    while (vec[1].iov_len) {
        ssize_t n = writev(sock, vec, 2);
        if (n < 0) {
            REQUIRE(errno == EAGAIN);
            struct pollfd wait = {.fd = sock, .events = POLLOUT};
            REQUIRE(poll(&wait, 1, 5000) == 1);
            ++blocked;
            continue;
        }
        for (int i = 0; i < 2; ++i) {
            size_t part = (size_t)n < vec[i].iov_len ? (size_t)n : vec[i].iov_len;
            vec[i].iov_base = (char *)vec[i].iov_base + part;
            vec[i].iov_len -= part;
            n -= part;
        }
    }
    REQUIRE(blocked);
}

int main(int argc, char **argv)
{
    REQUIRE(argc == 2);
    int enabled = !strcmp(argv[1], "enabled");
    int sock = socket(AF_UNIX, SOCK_STREAM, 0);
    struct sockaddr_un addr = {.sun_family = AF_UNIX, .sun_path = "/fixture/import"};
    REQUIRE(connect(sock, (struct sockaddr *)&addr, sizeof(addr)) == 0);
    receive(sock, 'p', 0);
    if (enabled) {
        /* A device, a socket and a file on disk. */
        receive(sock, 'c', 0);
        receive(sock, 's', 0);
        receive(sock, 'f', 0);
        kill_reader(receive(sock, 't', 1));
        /* Venus shares memory through memfds. */
        int shm = receive(sock, 'm', 1);
        unsigned char *q = mmap(NULL, 1, PROT_READ | PROT_WRITE, MAP_SHARED, shm, 0);
        REQUIRE(q != MAP_FAILED && *q == 42);
    }
    int fd = receive(sock, 'd', enabled);
    if (!enabled)
        return 0;

    long page = sysconf(_SC_PAGESIZE);
    REQUIRE(page > 0);
    size_t len = 256 * page;
    DENIED(mmap(NULL, page, PROT_READ, MAP_PRIVATE, fd, 0) == MAP_FAILED, EACCES);
    DENIED(mmap(NULL, page, PROT_EXEC, MAP_SHARED, fd, 0) == MAP_FAILED, EACCES);
    DENIED(mmap(NULL, len + page, PROT_READ, MAP_SHARED, fd, 0) == MAP_FAILED, EACCES);
    DENIED(mmap(NULL, page, PROT_READ, MAP_SHARED, fd, page) == MAP_FAILED, EACCES);
    struct dma_buf_sync sync = {.flags = DMA_BUF_SYNC_START | DMA_BUF_SYNC_READ};
    DENIED(ioctl(fd, DMA_BUF_IOCTL_SYNC, &sync) == -1, ENOTTY);
    unsigned char *p = mmap(NULL, len, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
    REQUIRE(p != MAP_FAILED);
    REQUIRE(close(fd) == 0);
    DENIED(mprotect(p, page, PROT_READ | PROT_EXEC) == -1, EACCES);
    REQUIRE(mremap(p, len, len + page, MREMAP_MAYMOVE) == MAP_FAILED);
    REQUIRE(p[0] == 42);
    check_fork(p);
    for (size_t i = 0; i < len / 4; ++i)
        ((unsigned *)p)[i] = i * 2654435761u;
    p[len - 1] = 77;
    send_mapping(sock, p, len);
    REQUIRE(munmap(p, len) == 0);
    return 0;
}
