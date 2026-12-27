/* Receive two descriptors from the local test fixture. Never open a device
 * in the guest. The fixture checks the bytes after this process exits. */
#define _GNU_SOURCE
#include <errno.h>
#include <linux/dma-buf.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <sys/socket.h>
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

int main(int argc, char **argv)
{
    REQUIRE(argc == 2);
    int enabled = !strcmp(argv[1], "enabled");
    int sock = socket(AF_UNIX, SOCK_STREAM, 0);
    struct sockaddr_un addr = {.sun_family = AF_UNIX, .sun_path = "/fixture/import"};
    REQUIRE(connect(sock, (struct sockaddr *)&addr, sizeof(addr)) == 0);
    receive(sock, 'p', 0);
    int fd = receive(sock, 'd', enabled);
    close(sock);
    if (!enabled)
        return 0;

    long page = sysconf(_SC_PAGESIZE);
    REQUIRE(page > 0);
    REQUIRE(mmap(NULL, page, PROT_READ, MAP_PRIVATE, fd, 0) == MAP_FAILED);
    REQUIRE(mmap(NULL, page, PROT_EXEC, MAP_SHARED, fd, 0) == MAP_FAILED);
    REQUIRE(mmap(NULL, 3 * page, PROT_READ, MAP_SHARED, fd, 0) == MAP_FAILED);
    REQUIRE(mmap(NULL, page, PROT_READ, MAP_SHARED, fd, page) == MAP_FAILED);
    struct dma_buf_sync sync = {.flags = DMA_BUF_SYNC_START | DMA_BUF_SYNC_READ};
    REQUIRE(ioctl(fd, DMA_BUF_IOCTL_SYNC, &sync) == -1 && errno == ENOTTY);
    unsigned char *p = mmap(NULL, 2 * page, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
    REQUIRE(p != MAP_FAILED);
    REQUIRE(close(fd) == 0);
    REQUIRE(mprotect(p, page, PROT_READ | PROT_EXEC) == -1);
    REQUIRE(mremap(p, 2 * page, 3 * page, MREMAP_MAYMOVE) == MAP_FAILED);
    REQUIRE(p[0] == 42);
    p[2 * page - 1] = 77;
    REQUIRE(munmap(p, 2 * page) == 0);
    return 0;
}
