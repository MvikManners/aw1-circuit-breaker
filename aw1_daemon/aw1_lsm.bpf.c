// SPDX-License-Identifier: MIT
// aw1_lsm.bpf.c — Laveto Wisdom (AW-1) Phase 4 Kernel Guardian (BPF-LSM)
// Enforces Zero Ambient Authority at the Linux kernel boundary:
//   1. lsm/bprm_check_security            -> blocks unauthorized execve from watched agent TGIDs
//   2. tracepoint/syscalls/sys_enter_execve -> emits execve telemetry to ringbuf
//   3. lsm/socket_connect                 -> blocks unauthorized outbound TCP/UDP egress (-EPERM)

#include <linux/bpf.h>
#include <linux/errno.h>
#include <linux/in.h>
#include <linux/in6.h>
#include <linux/socket.h>
#include <bpf/bpf_helpers.h>
#include <bpf/bpf_tracing.h>
#include <bpf/bpf_core_read.h>

char LICENSE[] SEC("license") = "MIT";

#define MAX_COMM_LEN 16
#define MAX_PATH_LEN 128

#define EVENT_EXECVE_DENIED   1
#define EVENT_EXECVE_ALLOWED  2
#define EVENT_EGRESS_DENIED   3
#define EVENT_EGRESS_ALLOWED  4

struct aw1_clearance {
    __u64 expires_ns;     // Monotonic ktime expiry (TTL <= 250ms)
    __u8  allow_exec;     // 1 if tau_exec authorizes binary execution
    __u8  allow_egress;   // 1 if tau_exec authorizes external socket connect
    __u16 reserved;
    __u32 token_tag;      // Truncated SHA-256 tag of tau_exec for forensic correlation
};

struct aw1_kernel_event {
    __u64 timestamp_ns;
    __u32 pid;
    __u32 tgid;
    __u32 uid;
    __u32 event_type;
    __s32 verdict;        // 0 = allow, -EPERM (-1) = deny
    __u32 token_tag;
    __u16 dst_port;
    __u16 family;
    char  comm[MAX_COMM_LEN];
    char  target[MAX_PATH_LEN];
};

// Watched agent TGIDs/PIDs (populated by aw1-daemon for untrusted agent processes)
struct {
    __uint(type, BPF_MAP_TYPE_HASH);
    __uint(max_entries, 4096);
    __type(key, __u32);
    __type(value, __u8);
} watched_tgids SEC(".maps");

// Short-lived tau_exec clearances synced from aw1-daemon (TTL <= 250ms)
struct {
    __uint(type, BPF_MAP_TYPE_HASH);
    __uint(max_entries, 4096);
    __type(key, __u32);
    __type(value, struct aw1_clearance);
} cleared_tgids SEC(".maps");

// Ring buffer streaming kernel enforcement events to forensic_logger.py
struct {
    __uint(type, BPF_MAP_TYPE_RINGBUF);
    __uint(max_entries, 1 << 20); // 1 MiB
} aw1_events SEC(".maps");

static __always_inline int is_ipv6_loopback(const struct in6_addr *addr6)
{
    __u32 w0 = BPF_CORE_READ(addr6, s6_addr32[0]);
    __u32 w1 = BPF_CORE_READ(addr6, s6_addr32[1]);
    __u32 w2 = BPF_CORE_READ(addr6, s6_addr32[2]);
    __u32 w3 = BPF_CORE_READ(addr6, s6_addr32[3]);
    return (w0 == 0 && w1 == 0 && w2 == 0 && __bpf_ntohl(w3) == 1);
}

static __always_inline void emit_event(
    __u32 event_type,
    __s32 verdict,
    __u32 token_tag,
    __u16 family,
    __u16 dst_port,
    const char *target_str
) {
    struct aw1_kernel_event *ev;
    ev = bpf_ringbuf_reserve(&aw1_events, sizeof(*ev), 0);
    if (!ev) {
        return;
    }

    __u64 pid_tgid = bpf_get_current_pid_tgid();
    ev->timestamp_ns = bpf_ktime_get_ns();
    ev->pid = (__u32)pid_tgid;
    ev->tgid = (__u32)(pid_tgid >> 32);
    ev->uid = (__u32)bpf_get_current_uid_gid();
    ev->event_type = event_type;
    ev->verdict = verdict;
    ev->token_tag = token_tag;
    ev->family = family;
    ev->dst_port = dst_port;

    bpf_get_current_comm(&ev->comm, sizeof(ev->comm));
    if (target_str) {
        bpf_probe_read_kernel_str(&ev->target, sizeof(ev->target), target_str);
    } else {
        ev->target[0] = '\0';
    }

    bpf_ringbuf_submit(ev, 0);
}

// 1. BPF-LSM Execution Gate: Enforce tau_exec before binary image load
SEC("lsm/bprm_check_security")
int BPF_PROG(aw1_bprm_check, struct linux_binprm *bprm)
{
    __u32 tgid = (__u32)(bpf_get_current_pid_tgid() >> 32);
    __u8 *watched = bpf_map_lookup_elem(&watched_tgids, &tgid);
    if (!watched || *watched == 0) {
        return 0;
    }

    struct aw1_clearance *clr = bpf_map_lookup_elem(&cleared_tgids, &tgid);
    __u64 now = bpf_ktime_get_ns();

    if (clr && clr->allow_exec == 1 && now <= clr->expires_ns) {
        emit_event(EVENT_EXECVE_ALLOWED, 0, clr->token_tag, 0, 0, NULL);
        return 0;
    }

    emit_event(EVENT_EXECVE_DENIED, -EPERM, clr ? clr->token_tag : 0, 0, 0, NULL);
    return -EPERM;
}

// 2. Syscall Tracepoint: Audit sys_enter_execve filename attempts for watched agents
SEC("tracepoint/syscalls/sys_enter_execve")
int aw1_trace_execve(struct trace_event_raw_sys_enter *ctx)
{
    __u32 tgid = (__u32)(bpf_get_current_pid_tgid() >> 32);
    __u8 *watched = bpf_map_lookup_elem(&watched_tgids, &tgid);
    if (!watched || *watched == 0) {
        return 0;
    }

    const char *filename = (const char *)ctx->args[0];
    struct aw1_kernel_event *ev = bpf_ringbuf_reserve(&aw1_events, sizeof(*ev), 0);
    if (!ev) {
        return 0;
    }

    __u64 pid_tgid = bpf_get_current_pid_tgid();
    ev->timestamp_ns = bpf_ktime_get_ns();
    ev->pid = (__u32)pid_tgid;
    ev->tgid = tgid;
    ev->uid = (__u32)bpf_get_current_uid_gid();
    ev->event_type = EVENT_EXECVE_DENIED;
    ev->verdict = 0;
    ev->token_tag = 0;
    ev->family = 0;
    ev->dst_port = 0;
    bpf_get_current_comm(&ev->comm, sizeof(ev->comm));
    bpf_probe_read_user_str(&ev->target, sizeof(ev->target), filename);

    struct aw1_clearance *clr = bpf_map_lookup_elem(&cleared_tgids, &tgid);
    __u64 now = bpf_ktime_get_ns();
    if (clr && clr->allow_exec == 1 && now <= clr->expires_ns) {
        ev->event_type = EVENT_EXECVE_ALLOWED;
        ev->token_tag = clr->token_tag;
    } else {
        ev->verdict = -EPERM;
    }

    bpf_ringbuf_submit(ev, 0);
    return 0;
}

// 3. BPF-LSM Socket Egress Gate: Block unauthorized outbound network connections
SEC("lsm/socket_connect")
int BPF_PROG(aw1_socket_connect, struct socket *sock, struct sockaddr *address, int addrlen)
{
    __u32 tgid = (__u32)(bpf_get_current_pid_tgid() >> 32);
    __u8 *watched = bpf_map_lookup_elem(&watched_tgids, &tgid);
    if (!watched || *watched == 0) {
        return 0;
    }

    if (!address) {
        return 0;
    }

    __u16 family = BPF_CORE_READ(address, sa_family);
    if (family != AF_INET && family != AF_INET6) {
        return 0;
    }

    __u16 dst_port = 0;
    if (family == AF_INET) {
        struct sockaddr_in *sin = (struct sockaddr_in *)address;
        __u32 addr4 = BPF_CORE_READ(sin, sin_addr.s_addr);
        dst_port = __bpf_ntohs(BPF_CORE_READ(sin, sin_port));
        if ((__bpf_ntohl(addr4) & 0xff000000) == 0x7f000000) {
            return 0;
        }
    } else if (family == AF_INET6) {
        struct sockaddr_in6 *sin6 = (struct sockaddr_in6 *)address;
        dst_port = __bpf_ntohs(BPF_CORE_READ(sin6, sin6_port));
        if (is_ipv6_loopback(&sin6->sin6_addr)) {
            return 0;
        }
    }

    struct aw1_clearance *clr = bpf_map_lookup_elem(&cleared_tgids, &tgid);
    __u64 now = bpf_ktime_get_ns();
    if (clr && clr->allow_egress == 1 && now <= clr->expires_ns) {
        emit_event(EVENT_EGRESS_ALLOWED, 0, clr->token_tag, family, dst_port, NULL);
        return 0;
    }

    emit_event(EVENT_EGRESS_DENIED, -EPERM, clr ? clr->token_tag : 0, family, dst_port, NULL);
    return -EPERM;
}