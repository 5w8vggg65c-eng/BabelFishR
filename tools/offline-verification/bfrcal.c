/*
 * bfrcal - harmless, synthetic network attempts that calibrate the observer
 * used by tools/offline-verification/run.sh. The process name is the file
 * name, so copies of this one binary (bfrcal-ctl, bfrcal-child, bfrcal-mark)
 * are told apart in a capture.
 *
 *   NAME dns HOST                    look a name up (system resolver)
 *   NAME tcp HOST PORT TIMEOUT_MS    open a TCP connection; HTTP HEAD if it opens
 *   NAME udp IPV4 PORT TEXT          send one UDP datagram
 *   NAME mcast [IFADDR]              send one mDNS query to 224.0.0.251:5353, out of
 *                                    the interface with address IFADDR
 *   NAME spawn SECONDS PATH ARGS...  run PATH as a child; stop it after SECONDS
 *
 * Exit status 0 when the attempt succeeded, 1 when it failed (a failure is
 * expected for some calibration attempts), 2 on a usage error.
 */
#include <arpa/inet.h>
#include <errno.h>
#include <fcntl.h>
#include <netdb.h>
#include <netinet/in.h>
#include <poll.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/types.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>

static const char *me = "bfrcal";

static int do_dns(const char *host) {
    struct addrinfo hints, *res = NULL;
    memset(&hints, 0, sizeof hints);
    hints.ai_family = AF_UNSPEC;
    hints.ai_socktype = SOCK_STREAM;
    int rc = getaddrinfo(host, NULL, &hints, &res);
    printf("%s[%d] dns %s -> %s\n", me, (int)getpid(), host,
           rc ? gai_strerror(rc) : "resolved");
    if (res) freeaddrinfo(res);
    return rc ? 1 : 0;
}

static int do_tcp(const char *host, const char *port, int timeout_ms) {
    struct addrinfo hints, *res = NULL;
    memset(&hints, 0, sizeof hints);
    /* An IPv6 literal is tried as IPv6; names stay IPv4, as before. */
    hints.ai_family = strchr(host, ':') ? AF_INET6 : AF_INET;
    hints.ai_socktype = SOCK_STREAM;
    int rc = getaddrinfo(host, port, &hints, &res);
    if (rc) {
        printf("%s[%d] tcp %s:%s -> lookup failed: %s\n", me, (int)getpid(), host, port,
               gai_strerror(rc));
        return 1;
    }
    int fd = socket(res->ai_family, res->ai_socktype, res->ai_protocol);
    if (fd < 0) { perror("socket"); freeaddrinfo(res); return 1; }
    fcntl(fd, F_SETFL, fcntl(fd, F_GETFL, 0) | O_NONBLOCK);
    int ok = 0;
    if (connect(fd, res->ai_addr, res->ai_addrlen) == 0) {
        ok = 1;
    } else if (errno == EINPROGRESS) {
        struct pollfd p = {fd, POLLOUT, 0};
        if (poll(&p, 1, timeout_ms) == 1) {
            int err = 0;
            socklen_t len = sizeof err;
            getsockopt(fd, SOL_SOCKET, SO_ERROR, &err, &len);
            ok = (err == 0);
            if (!ok) errno = err;
        } else {
            errno = ETIMEDOUT;
        }
    }
    if (ok) {
        char request[256], reply[512];
        snprintf(request, sizeof request, "HEAD / HTTP/1.0\r\nHost: %s\r\n\r\n", host);
        fcntl(fd, F_SETFL, fcntl(fd, F_GETFL, 0) & ~O_NONBLOCK);
        struct timeval tv = {timeout_ms / 1000, (timeout_ms % 1000) * 1000};
        setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof tv);
        if (write(fd, request, strlen(request)) < 0) ok = 0;
        ssize_t got = read(fd, reply, sizeof reply - 1);
        reply[got > 0 ? got : 0] = 0;
        char *eol = strpbrk(reply, "\r\n");
        if (eol) *eol = 0;
        printf("%s[%d] tcp %s:%s -> connected; reply: %s\n", me, (int)getpid(), host, port,
               got > 0 ? reply : "(none)");
    } else {
        printf("%s[%d] tcp %s:%s -> not connected: %s\n", me, (int)getpid(), host, port,
               strerror(errno));
    }
    close(fd);
    freeaddrinfo(res);
    return ok ? 0 : 1;
}

static int send_datagram(const char *ip, int port, const void *data, size_t size,
                         const char *what, const char *ifaddr) {
    int fd = socket(AF_INET, SOCK_DGRAM, 0);
    if (fd < 0) { perror("socket"); return 1; }
    if (ifaddr && *ifaddr) {
        struct in_addr out;
        inet_pton(AF_INET, ifaddr, &out);
        if (setsockopt(fd, IPPROTO_IP, IP_MULTICAST_IF, &out, sizeof out) < 0)
            perror("IP_MULTICAST_IF");
    }
    struct sockaddr_in to;
    memset(&to, 0, sizeof to);
    to.sin_family = AF_INET;
    to.sin_port = htons((unsigned short)port);
    inet_pton(AF_INET, ip, &to.sin_addr);
    ssize_t sent = sendto(fd, data, size, 0, (struct sockaddr *)&to, sizeof to);
    printf("%s[%d] %s %s:%d -> %s\n", me, (int)getpid(), what, ip, port,
           sent < 0 ? strerror(errno) : "sent");
    close(fd);
    return sent < 0 ? 1 : 0;
}

static int do_mcast(const char *ifaddr) {
    /* A standard mDNS question: PTR _bfrcal._tcp.local, class IN. */
    static const unsigned char query[] = {
        0, 0, 0, 0, 0, 1, 0, 0, 0, 0, 0, 0,
        7, '_', 'b', 'f', 'r', 'c', 'a', 'l',
        4, '_', 't', 'c', 'p',
        5, 'l', 'o', 'c', 'a', 'l', 0,
        0, 12, 0, 1};
    return send_datagram("224.0.0.251", 5353, query, sizeof query, "mdns-query", ifaddr);
}

static int do_spawn(int seconds, char **argv) {
    pid_t child = fork();
    if (child < 0) { perror("fork"); return 1; }
    if (child == 0) {
        execv(argv[0], argv);
        perror("execv");
        _exit(127);
    }
    printf("%s[%d] spawned %s as %d\n", me, (int)getpid(), argv[0], (int)child);
    fflush(stdout);
    int status = 0;
    for (int waited = 0; waited < seconds * 10; waited++) {
        if (waitpid(child, &status, WNOHANG) == child)
            return WIFEXITED(status) ? WEXITSTATUS(status) : 1;
        usleep(100000);
    }
    kill(child, SIGTERM);
    waitpid(child, &status, 0);
    printf("%s[%d] stopped %d after %d s\n", me, (int)getpid(), (int)child, seconds);
    return 0;
}

int main(int argc, char **argv) {
    const char *slash = strrchr(argv[0], '/');
    me = slash ? slash + 1 : argv[0];
    setvbuf(stdout, NULL, _IOLBF, 0);
    if (argc >= 3 && !strcmp(argv[1], "dns")) return do_dns(argv[2]);
    if (argc >= 5 && !strcmp(argv[1], "tcp")) return do_tcp(argv[2], argv[3], atoi(argv[4]));
    if (argc >= 5 && !strcmp(argv[1], "udp"))
        return send_datagram(argv[2], atoi(argv[3]), argv[4], strlen(argv[4]), "udp", NULL);
    if (argc >= 2 && !strcmp(argv[1], "mcast")) return do_mcast(argc >= 3 ? argv[2] : NULL);
    if (argc >= 4 && !strcmp(argv[1], "spawn")) return do_spawn(atoi(argv[2]), argv + 3);
    fprintf(stderr, "usage: %s dns|tcp|udp|mcast|spawn ...\n", me);
    return 2;
}
