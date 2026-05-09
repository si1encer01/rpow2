// Native multi-threaded miner for rpow2.com browser PoW.
// Optimized single-block SHA256 path for SHA256(prefix || uint64_le(nonce)).
#include <errno.h>
#include <openssl/sha.h>
#include <pthread.h>
#include <signal.h>
#include <stdatomic.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <unistd.h>

static atomic_int g_found = 0;
static atomic_ullong g_solution = 0;
static atomic_int g_stop = 0;

typedef struct {
    int tid;
    int nthreads;
    int difficulty_bits;
    int single_block;
    SHA256_CTX base_ctx;       // fallback path: SHA256(prefix) mid-state
    SHA256_CTX init_ctx;       // optimized path: initial SHA256 IV ctx
    uint8_t block_template[64];
    size_t nonce_off;
    atomic_ullong hashes;
} worker_arg_t;

static double now_sec(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (double)ts.tv_sec + (double)ts.tv_nsec / 1e9;
}

static int hexval(char c) {
    if (c >= '0' && c <= '9') return c - '0';
    if (c >= 'a' && c <= 'f') return c - 'a' + 10;
    if (c >= 'A' && c <= 'F') return c - 'A' + 10;
    return -1;
}

static uint8_t *parse_hex(const char *hex, size_t *out_len) {
    size_t n = strlen(hex);
    if (n % 2 != 0) return NULL;
    uint8_t *buf = (uint8_t *)malloc(n / 2 ? n / 2 : 1);
    if (!buf) return NULL;
    for (size_t i = 0; i < n / 2; i++) {
        int hi = hexval(hex[2*i]);
        int lo = hexval(hex[2*i + 1]);
        if (hi < 0 || lo < 0) { free(buf); return NULL; }
        buf[i] = (uint8_t)((hi << 4) | lo);
    }
    *out_len = n / 2;
    return buf;
}

static int trailing_zero_bits(const uint8_t h[SHA256_DIGEST_LENGTH]) {
    int z = 0;
    for (int i = SHA256_DIGEST_LENGTH - 1; i >= 0; --i) {
        uint8_t b = h[i];
        if (b == 0) { z += 8; continue; }
        for (int bit = 0; bit < 8; ++bit) {
            if ((b & (uint8_t)(1u << bit)) == 0) z++;
            else return z;
        }
    }
    return z;
}

static inline int digest_has_trailing_zero_bits_words(const SHA_LONG h[8], int bits) {
    int remaining = bits;
    if (remaining <= 0) return 1;
    for (int i = 7; i >= 0; --i) {
        uint32_t w = (uint32_t)h[i];
        if (remaining >= 32) {
            if (w != 0) return 0;
            remaining -= 32;
            if (remaining <= 0) return 1;
        } else {
            uint32_t mask = (1u << remaining) - 1u;
            return (w & mask) == 0;
        }
    }
    return 1;
}

static void on_sigint(int sig) {
    (void)sig;
    atomic_store(&g_stop, 1);
}

static inline void put_u64_le(uint8_t *p, uint64_t x) {
    p[0] = (uint8_t)x;
    p[1] = (uint8_t)(x >> 8);
    p[2] = (uint8_t)(x >> 16);
    p[3] = (uint8_t)(x >> 24);
    p[4] = (uint8_t)(x >> 32);
    p[5] = (uint8_t)(x >> 40);
    p[6] = (uint8_t)(x >> 48);
    p[7] = (uint8_t)(x >> 56);
}

static void *worker_main(void *ptr) {
    worker_arg_t *arg = (worker_arg_t *)ptr;
    uint64_t nonce = (uint64_t)arg->tid;
    uint64_t step = (uint64_t)arg->nthreads;
    uint8_t nonce_bytes[8];
    uint8_t hash[SHA256_DIGEST_LENGTH];
    uint8_t block[64];
    if (arg->single_block) memcpy(block, arg->block_template, sizeof(block));
    unsigned long long local = 0;

    while (!atomic_load_explicit(&g_found, memory_order_relaxed) && !atomic_load_explicit(&g_stop, memory_order_relaxed)) {
        if (arg->single_block) {
            put_u64_le(block + arg->nonce_off, nonce);
            SHA256_CTX ctx = arg->init_ctx;
            SHA256_Transform(&ctx, block);
            local++;
            if (digest_has_trailing_zero_bits_words(ctx.h, arg->difficulty_bits)) {
                int expected = 0;
                if (atomic_compare_exchange_strong(&g_found, &expected, 1)) {
                    atomic_store(&g_solution, (unsigned long long)nonce);
                }
                break;
            }
        } else {
            put_u64_le(nonce_bytes, nonce);
            SHA256_CTX ctx = arg->base_ctx;
            SHA256_Update(&ctx, nonce_bytes, sizeof(nonce_bytes));
            SHA256_Final(hash, &ctx);
            local++;
            if (trailing_zero_bits(hash) >= arg->difficulty_bits) {
                int expected = 0;
                if (atomic_compare_exchange_strong(&g_found, &expected, 1)) {
                    atomic_store(&g_solution, (unsigned long long)nonce);
                }
                break;
            }
        }
        nonce += step;
        if ((local & 0x3fffULL) == 0) {
            atomic_fetch_add_explicit(&arg->hashes, local, memory_order_relaxed);
            local = 0;
        }
    }
    if (local) atomic_fetch_add_explicit(&arg->hashes, local, memory_order_relaxed);
    return NULL;
}

static unsigned long long total_hashes(worker_arg_t *args, int n) {
    unsigned long long s = 0;
    for (int i = 0; i < n; ++i) s += atomic_load_explicit(&args[i].hashes, memory_order_relaxed);
    return s;
}

static void build_single_block_template(uint8_t block[64], const uint8_t *prefix, size_t prefix_len) {
    memset(block, 0, 64);
    memcpy(block, prefix, prefix_len);
    size_t msg_len = prefix_len + 8;
    block[msg_len] = 0x80;
    uint64_t bit_len = (uint64_t)msg_len * 8u;
    // SHA-256 length field is big-endian 64-bit at block[56..63].
    block[56] = (uint8_t)(bit_len >> 56);
    block[57] = (uint8_t)(bit_len >> 48);
    block[58] = (uint8_t)(bit_len >> 40);
    block[59] = (uint8_t)(bit_len >> 32);
    block[60] = (uint8_t)(bit_len >> 24);
    block[61] = (uint8_t)(bit_len >> 16);
    block[62] = (uint8_t)(bit_len >> 8);
    block[63] = (uint8_t)(bit_len);
}

int main(int argc, char **argv) {
    if (argc < 4) {
        fprintf(stderr, "usage: %s <nonce_prefix_hex> <difficulty_bits> <threads>\n", argv[0]);
        return 2;
    }
    const char *prefix_hex = argv[1];
    int difficulty_bits = atoi(argv[2]);
    int nthreads = atoi(argv[3]);
    if (difficulty_bits < 0 || difficulty_bits > 256 || nthreads < 1 || nthreads > 4096) {
        fprintf(stderr, "bad difficulty_bits or threads\n");
        return 2;
    }
    size_t prefix_len = 0;
    uint8_t *prefix = parse_hex(prefix_hex, &prefix_len);
    if (!prefix) {
        fprintf(stderr, "bad nonce_prefix hex\n");
        return 2;
    }
    signal(SIGINT, on_sigint);
    signal(SIGTERM, on_sigint);

    SHA256_CTX base;
    SHA256_Init(&base);
    SHA256_Update(&base, prefix, prefix_len);

    SHA256_CTX init_ctx;
    SHA256_Init(&init_ctx);

    int single_block = (prefix_len + 8 <= 55);
    uint8_t block_template[64];
    if (single_block) build_single_block_template(block_template, prefix, prefix_len);
    free(prefix);

    pthread_t *threads = calloc((size_t)nthreads, sizeof(pthread_t));
    worker_arg_t *args = calloc((size_t)nthreads, sizeof(worker_arg_t));
    if (!threads || !args) {
        fprintf(stderr, "calloc failed\n");
        return 1;
    }
    atomic_store(&g_found, 0);
    atomic_store(&g_solution, 0);
    atomic_store(&g_stop, 0);

    double start = now_sec();
    for (int i = 0; i < nthreads; ++i) {
        args[i].tid = i;
        args[i].nthreads = nthreads;
        args[i].difficulty_bits = difficulty_bits;
        args[i].single_block = single_block;
        args[i].base_ctx = base;
        args[i].init_ctx = init_ctx;
        args[i].nonce_off = prefix_len;
        if (single_block) memcpy(args[i].block_template, block_template, sizeof(block_template));
        atomic_init(&args[i].hashes, 0);
        int rc = pthread_create(&threads[i], NULL, worker_main, &args[i]);
        if (rc != 0) {
            fprintf(stderr, "pthread_create %d failed: %s\n", i, strerror(rc));
            atomic_store(&g_stop, 1);
            nthreads = i;
            break;
        }
    }

    double last = start;
    unsigned long long last_hashes = 0;
    while (!atomic_load(&g_found) && !atomic_load(&g_stop)) {
        struct timespec req = {0, 100000000L};
        nanosleep(&req, NULL);
        unsigned long long h = total_hashes(args, nthreads);
        double t = now_sec();
        if (t - last >= 5.0) {
            double rate = (h - last_hashes) / (t - last) / 1e6;
            double avg = h / (t - start) / 1e6;
            fprintf(stderr, "PROGRESS hashes=%llu elapsed=%.1fs rate=%.2f MH/s avg=%.2f MH/s threads=%d mode=%s\n", h, t-start, rate, avg, nthreads, single_block ? "transform" : "fallback");
            fflush(stderr);
            last = t;
            last_hashes = h;
        }
    }
    for (int i = 0; i < nthreads; ++i) pthread_join(threads[i], NULL);
    unsigned long long h = total_hashes(args, nthreads);
    double elapsed = now_sec() - start;
    if (atomic_load(&g_found)) {
        printf("FOUND %llu %llu %.3f %.3f\n",
               atomic_load(&g_solution), h, elapsed, h / elapsed / 1e6);
        fflush(stdout);
        return 0;
    }
    fprintf(stderr, "ABORTED hashes=%llu elapsed=%.3f\n", h, elapsed);
    return 130;
}
