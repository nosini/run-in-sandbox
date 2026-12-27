/* Receive two descriptors from the local test fixture. Never open a device
 * in the guest. The fixture checks the bytes after this process exits. */
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <linux/dma-buf.h>
#include <poll.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <sys/socket.h>
#include <sys/uio.h>
#include <sys/un.h>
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
    int fd = receive(sock, 'd', enabled);
    if (!enabled)
        return 0;

    long page = sysconf(_SC_PAGESIZE);
    REQUIRE(page > 0);
    size_t len = 256 * page;
    REQUIRE(mmap(NULL, page, PROT_READ, MAP_PRIVATE, fd, 0) == MAP_FAILED);
    REQUIRE(mmap(NULL, page, PROT_EXEC, MAP_SHARED, fd, 0) == MAP_FAILED);
    REQUIRE(mmap(NULL, len + page, PROT_READ, MAP_SHARED, fd, 0) == MAP_FAILED);
    REQUIRE(mmap(NULL, page, PROT_READ, MAP_SHARED, fd, page) == MAP_FAILED);
    struct dma_buf_sync sync = {.flags = DMA_BUF_SYNC_START | DMA_BUF_SYNC_READ};
    REQUIRE(ioctl(fd, DMA_BUF_IOCTL_SYNC, &sync) == -1 && errno == ENOTTY);
    unsigned char *p = mmap(NULL, len, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
    REQUIRE(p != MAP_FAILED);
    REQUIRE(close(fd) == 0);
    REQUIRE(mprotect(p, page, PROT_READ | PROT_EXEC) == -1);
    REQUIRE(mremap(p, len, len + page, MREMAP_MAYMOVE) == MAP_FAILED);
    REQUIRE(p[0] == 42);
    for (size_t i = 0; i < len / 4; ++i)
        ((unsigned *)p)[i] = i * 2654435761u;
    p[len - 1] = 77;
    send_mapping(sock, p, len);
    REQUIRE(munmap(p, len) == 0);
    return 0;
}
