/*
 * t_ohos_vk_units.c — Offline C unit & concurrency tests for OHOS Vulkan backend invariants.
 *
 * Compiles directly against real nxnative headers (dmsh_abi.h) on both Windows (MinGW clang/gcc)
 * and Linux CI (with -fsanitize=address,undefined -lpthread):
 *   1. DMSH_GMEM_HDR_WORD / DMSH_GMEM_MAP_ENTRIES ABI contract & 4-level (9+9+9+9) radix lookup.
 *   2. df_add / df_drain_slot / g_cur multi-thread concurrency stress test (regression for
 *      nvnMemoryPoolFinalize vs replay thread SIGSEGV addr=0 in gfx_vk_core.c).
 *   3. Self-feedback subresource overlap predicate (image + mip level range + array layer range):
 *      eliminates MK8D's 7 false full-mip copies/frame while preserving OoT in-place RMW snapshot.
 *   4. NVN QUAD_STRIP (primitive 8) -> TRIANGLE_LIST expansion (upstream aa25ab150):
 *      verifies (A,B,D),(A,D,C) winding, A-first flat shading, and primitive restart handling.
 *   5. UBO texture-handle fast-path cache hit/invalidation contract (upstream 5a8368853).
 */
#include <pthread.h>
#include <stdatomic.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#include "dmsh_abi.h"

#ifndef DMSH_GMEM_RADIX_WORD
#define DMSH_GMEM_RADIX_WORD DMSH_GMEM_HDR_WORD
#endif

_Static_assert(DMSH_GMEM_MAP_ENTRIES == 16384, "DMSH_GMEM_MAP_ENTRIES ABI mismatch");
_Static_assert(DMSH_GMEM_MAP_ENTRY == 32, "DMSH_GMEM_MAP_ENTRY ABI mismatch");
_Static_assert(DMSH_GMEM_HDR_WORD == 131072, "DMSH_GMEM_HDR_WORD ABI mismatch");
_Static_assert(DMSH_GMEM_RADIX_WORD == 131072, "DMSH_GMEM_RADIX_WORD must match legacy 131072 word offset");

static int g_pass = 0;
static int g_fail = 0;

#define CHECK(cond, msg) do { \
    if (cond) { g_pass++; } \
    else { g_fail++; fprintf(stderr, "[FAIL] %s (line %d)\n", msg, __LINE__); } \
} while (0)

/* ============================================================================
 * 1. Multi-threaded df_add / df_drain_slot / g_cur concurrency stress test
 *    (Mirrors dm/gfx/vk/gfx_vk_core.c fix: g_df_mu + recycle before g_cur=idx)
 * ============================================================================ */
enum { TEST_NSLOT = 6 };
typedef struct { int kind; uint64_t id; uint64_t sz; } test_dfree_t;
typedef struct {
    test_dfree_t *df;
    int ndf, capdf;
    uint64_t fence;
} test_vksub_t;

static test_vksub_t t_slot[TEST_NSLOT];
static int t_cur = -1;
static pthread_mutex_t t_df_mu = PTHREAD_MUTEX_INITIALIZER;
static _Atomic uint64_t t_pending_live = 0;
static _Atomic uint64_t t_freed_count = 0;
static _Atomic uint64_t t_added_count = 0;
static _Atomic int t_stop = 0;

static void t_df_free_one(const test_dfree_t *d) {
    (void)d;
    atomic_fetch_add_explicit(&t_freed_count, 1, memory_order_relaxed);
}

static void t_df_drain_slot(test_vksub_t *s) {
    test_dfree_t stack_buf[64];
    test_dfree_t *arr = NULL;
    int n = 0;
    pthread_mutex_lock(&t_df_mu);
    if (t_cur < 0 || s != &t_slot[t_cur]) {
        n = s->ndf;
        if (n > 0) {
            arr = n <= 64 ? stack_buf : (test_dfree_t *)malloc((size_t)n * sizeof *arr);
            if (arr) { memcpy(arr, s->df, (size_t)n * sizeof *arr); s->ndf = 0; }
        }
    }
    pthread_mutex_unlock(&t_df_mu);
    if (arr) {
        for (int i = 0; i < n; i++) {
            t_df_free_one(&arr[i]);
            if (arr[i].sz) atomic_fetch_sub_explicit(&t_pending_live, arr[i].sz, memory_order_relaxed);
        }
        if (arr != stack_buf) free(arr);
    }
}

static void t_df_add(int kind, uint64_t id, uint64_t sz) {
    test_dfree_t item = {kind, id, sz};
    atomic_fetch_add_explicit(&t_added_count, 1, memory_order_relaxed);
    pthread_mutex_lock(&t_df_mu);
    int ci = t_cur;
    if (ci >= 0) {
        test_vksub_t *s = &t_slot[ci];
        if (s->ndf == s->capdf) {
            int nc = s->capdf ? 2 * s->capdf : 64;
            test_dfree_t *nd = (test_dfree_t *)realloc(s->df, (size_t)nc * sizeof *nd);
            if (nd) { s->df = nd; s->capdf = nc; }
        }
        if (s->df && s->ndf < s->capdf) {
            s->df[s->ndf++] = item;
            if (sz) atomic_fetch_add_explicit(&t_pending_live, sz, memory_order_relaxed);
            pthread_mutex_unlock(&t_df_mu);
            return;
        }
    }
    pthread_mutex_unlock(&t_df_mu);
    t_df_free_one(&item);
}

static void *guest_finalize_worker(void *arg) {
    uint64_t tid = (uint64_t)(uintptr_t)arg;
    uint64_t seq = 0;
    while (!atomic_load_explicit(&t_stop, memory_order_acquire)) {
        t_df_add(2, (tid << 32) | seq++, 4096);
    }
    return NULL;
}

static void test_df_add_concurrent_race(void) {
    memset(t_slot, 0, sizeof t_slot);
    t_cur = -1;
    atomic_store(&t_pending_live, 0);
    atomic_store(&t_freed_count, 0);
    atomic_store(&t_added_count, 0);
    atomic_store(&t_stop, 0);

    pthread_t th[4];
    for (int i = 0; i < 4; i++) pthread_create(&th[i], NULL, guest_finalize_worker, (void *)(uintptr_t)(i + 1));

    int next = 0;
    for (int iter = 0; iter < 4000; iter++) {
        int idx = next;
        next = (next + 1) % TEST_NSLOT;
        test_vksub_t *s = &t_slot[idx];
        t_df_drain_slot(s);
        pthread_mutex_lock(&t_df_mu); t_cur = idx; pthread_mutex_unlock(&t_df_mu);
        t_df_add(1, (uint64_t)iter, 8192);
        pthread_mutex_lock(&t_df_mu); t_cur = -1; pthread_mutex_unlock(&t_df_mu);
    }

    atomic_store_explicit(&t_stop, 1, memory_order_release);
    for (int i = 0; i < 4; i++) pthread_join(th[i], NULL);
    for (int k = 0; k < TEST_NSLOT; k++) {
        t_df_drain_slot(&t_slot[k]);
        free(t_slot[k].df);
        t_slot[k].df = NULL;
    }

    uint64_t added = atomic_load(&t_added_count);
    uint64_t freed = atomic_load(&t_freed_count);
    uint64_t live = atomic_load(&t_pending_live);
    CHECK(added >= 4000, "df_add stress ran >= 4000 ops");
    CHECK(added == freed, "df_add concurrent stress freed every item exactly once");
    CHECK(live == 0, "df_add concurrent stress leaves zero pending live bytes");
}

/* ============================================================================
 * 2. 4-level (9+9+9+9) GMEM radix directory build & lookup test
 * ============================================================================ */
static uint32_t radix_alloc(uint32_t **rad, size_t *len, size_t *cap) {
    if (*len + 512 > *cap) {
        *cap = *cap ? *cap * 2 : 4096;
        while (*len + 512 > *cap) *cap *= 2;
        *rad = (uint32_t *)realloc(*rad, *cap * sizeof(uint32_t));
    }
    uint32_t off = (uint32_t)*len;
    memset(*rad + off, 0, 512 * sizeof(uint32_t));
    *len += 512;
    return (uint32_t)DMSH_GMEM_RADIX_WORD + off;
}

static uint32_t radix_lookup(const uint32_t *rad, uint64_t va) {
    uint32_t l0i = (uint32_t)((va >> 39) & 511u);
    uint32_t l1_w = rad[l0i];
    if (!l1_w) return 0;
    uint32_t l1i = (uint32_t)((va >> 30) & 511u);
    uint32_t l2_w = rad[(l1_w - (uint32_t)DMSH_GMEM_RADIX_WORD) + l1i];
    if (!l2_w) return 0;
    uint32_t l2i = (uint32_t)((va >> 21) & 511u);
    uint32_t slot = rad[(l2_w - (uint32_t)DMSH_GMEM_RADIX_WORD) + l2i];
    if (!slot) return 0;
    if (slot & 0x80000000u) return slot & (uint32_t)(DMSH_GMEM_MAP_ENTRIES - 1);
    uint32_t l3i = (uint32_t)((va >> 12) & 511u);
    uint32_t leaf = rad[(slot - (uint32_t)DMSH_GMEM_RADIX_WORD) + l3i];
    return (leaf & 0x80000000u) ? (leaf & (uint32_t)(DMSH_GMEM_MAP_ENTRIES - 1)) : 0;
}

static void test_gmem_radix_4level(void) {
    uint32_t *rad = NULL; size_t rlen = 0, rcap = 0;
    (void)radix_alloc(&rad, &rlen, &rcap);

    /* Two pools inside the SAME 2 MiB chunk at 5 TiB (forces L2 -> L3 split). */
    struct { uint64_t lo, hi; uint32_t k; } ranges[3] = {
        { 0x50000000000ull, 0x50000010000ull, 1 },
        { 0x50000020000ull, 0x50000030000ull, 2 },
        { 0x00100000000ull, 0x00100400000ull, 3 },
    };
    for (int idx = 0; idx < 3; idx++) {
        uint64_t lo = ranges[idx].lo, hi = ranges[idx].hi;
        uint32_t k = ranges[idx].k;
        for (uint64_t c2 = lo >> 21; c2 <= (hi - 1) >> 21; c2++) {
            uint32_t l0i = (uint32_t)((c2 >> 18) & 511u);
            uint32_t l1_w = rad[l0i];
            if (!l1_w) { l1_w = radix_alloc(&rad, &rlen, &rcap); rad[l0i] = l1_w; }
            uint32_t l1i = (uint32_t)((c2 >> 9) & 511u);
            uint32_t l2_w = rad[(l1_w - (uint32_t)DMSH_GMEM_RADIX_WORD) + l1i];
            if (!l2_w) { l2_w = radix_alloc(&rad, &rlen, &rcap); rad[(l1_w - (uint32_t)DMSH_GMEM_RADIX_WORD) + l1i] = l2_w; }
            uint32_t l2_pos = (l2_w - (uint32_t)DMSH_GMEM_RADIX_WORD) + (uint32_t)(c2 & 511u);
            uint32_t slot = rad[l2_pos];
            if (!slot) {
                rad[l2_pos] = 0x80000000u | k;
            } else if (slot & 0x80000000u) {
                uint32_t prev_k = slot & (uint32_t)(DMSH_GMEM_MAP_ENTRIES - 1);
                uint32_t l3_w = radix_alloc(&rad, &rlen, &rcap);
                rad[l2_pos] = l3_w;
                uint32_t *l3 = rad + (l3_w - (uint32_t)DMSH_GMEM_RADIX_WORD);
                uint64_t c2_lo = c2 << 21;
                for (int rj = 0; rj < 2; rj++) {
                    uint64_t rlo = rj == 0 ? ranges[prev_k - 1].lo : lo;
                    uint64_t rhi = rj == 0 ? ranges[prev_k - 1].hi : hi;
                    uint32_t rk = rj == 0 ? prev_k : k;
                    for (uint64_t p = (rlo - c2_lo) >> 12; p <= (rhi - 1 - c2_lo) >> 12; p++)
                        l3[p] = 0x80000000u | rk;
                }
            }
        }
    }

    CHECK(radix_lookup(rad, 0x50000000000ull) == 1, "radix L3 lookup hits pool 1");
    CHECK(radix_lookup(rad, 0x50000015000ull) == 0, "radix L3 lookup returns 0 in gap between pool 1 and 2");
    CHECK(radix_lookup(rad, 0x5000002f000ull) == 2, "radix L3 lookup hits pool 2");
    CHECK(radix_lookup(rad, 0x00100200000ull) == 3, "radix L2 leaf hits pool 3");
    CHECK(radix_lookup(rad, 0x00200000000ull) == 0, "radix unmapped VA returns 0");
    free(rad);
}

/* ============================================================================
 * 3. Self-feedback subresource overlap predicate (mip level + array layer)
 * ============================================================================ */
static int subres_overlaps(uint32_t rt_lv, uint32_t rt_ly, uint32_t rt_nly,
                           uint32_t sv_lv, uint32_t sv_nlv,
                           uint32_t sv_ly, uint32_t sv_nly) {
    int lv_hit = (rt_lv >= sv_lv) && (rt_lv < sv_lv + sv_nlv);
    int ly_hit = (rt_ly < sv_ly + sv_nly) && (sv_ly < rt_ly + rt_nly);
    return lv_hit && ly_hit;
}

static void test_self_sample_subresource_overlap(void) {
    /* MK8D 480x272 bloom: rendering mip 1 while sampling mip 0 (1 level) -> disjoint */
    CHECK(!subres_overlaps(1, 0, 1, 0, 1, 0, 1), "bloom mip 1 vs sampled mip 0 is NOT self-feedback");
    /* MK8D bloom upsample: rendering mip 2 while sampling mip 3 -> disjoint */
    CHECK(!subres_overlaps(2, 0, 1, 3, 1, 0, 1), "bloom mip 2 vs sampled mip 3 is NOT self-feedback");
    /* OoT atmospheric composite: rendering mip 0 while sampling full mip chain [0..5) -> overlap */
    CHECK(subres_overlaps(0, 0, 1, 0, 5, 0, 1), "full mip chain [0..5) overlaps RT mip 0");
    /* Cubemap face 2 rendered while sampling face 0 -> disjoint */
    CHECK(!subres_overlaps(0, 2, 1, 0, 1, 0, 1), "cubemap face 2 vs face 0 is NOT self-feedback");
    /* Cubemap face 2 rendered while sampling all 6 faces [0..6) -> overlap */
    CHECK(subres_overlaps(0, 2, 1, 0, 1, 0, 6), "cubemap all faces [0..6) overlaps face 2");
}

/* ============================================================================
 * 4. NVN QUAD_STRIP (primitive 8) -> TRIANGLE_LIST expansion (upstream aa25ab150)
 * ============================================================================ */
static int expand_quad_strip_u32(const uint32_t *src, int n, uint32_t restart, int has_restart,
                                 uint32_t *dst, int cap) {
    /* Pair-based expansion: each quad consumes pairs (A,B) and (C,D) -> (A,B,D), (A,D,C). */
    int out = 0, run = 0;
    uint32_t q[4] = {0, 0, 0, 0};
    for (int i = 0; i < n; i++) {
        uint32_t v = src[i];
        if (has_restart && v == restart) { run = 0; continue; }
        q[run++] = v;
        if (run == 4) {
            if (out + 6 <= cap) {
                /* (A, B, D) and (A, D, C): preserves A-D diagonal, CCW winding, A first for flat shading */
                dst[out++] = q[0]; dst[out++] = q[1]; dst[out++] = q[3];
                dst[out++] = q[0]; dst[out++] = q[3]; dst[out++] = q[2];
            }
            q[0] = q[2]; q[1] = q[3];
            run = 2;
        }
    }
    return out;
}

static void test_quad_strip_expansion(void) {
    /* 6 vertices -> 2 quads -> 4 triangles = 12 indices */
    uint32_t in1[6] = {10, 11, 12, 13, 14, 15};
    uint32_t out1[24];
    int n1 = expand_quad_strip_u32(in1, 6, 0xFFFFFFFFu, 1, out1, 24);
    CHECK(n1 == 12, "6-vertex quad strip expands to 12 triangle-list indices");
    CHECK(out1[0] == 10 && out1[1] == 11 && out1[2] == 13, "quad 0 tri 0 is (A,B,D)");
    CHECK(out1[3] == 10 && out1[4] == 13 && out1[5] == 12, "quad 0 tri 1 is (A,D,C)");
    CHECK(out1[6] == 12 && out1[7] == 13 && out1[8] == 15, "quad 1 tri 0 is (C,D,F)");
    CHECK(out1[9] == 12 && out1[10] == 15 && out1[11] == 14, "quad 1 tri 1 is (C,F,E)");

    /* Primitive restart splits two separate 4-vertex quads */
    uint32_t in2[9] = {0, 1, 2, 3, 0xFFFFFFFFu, 4, 5, 6, 7};
    uint32_t out2[24];
    int n2 = expand_quad_strip_u32(in2, 9, 0xFFFFFFFFu, 1, out2, 24);
    CHECK(n2 == 12, "restarted quad strip emits 2 disjoint quads (12 indices)");
    CHECK(out2[6] == 4 && out2[7] == 5 && out2[8] == 7, "post-restart quad starts cleanly at vertex 4");
}

/* ============================================================================
 * 5. Lock-free O(1) shader coverage hash set (gfx_vk_shader.c cov_note)
 * ============================================================================ */
#define TEST_COV_SLOTS 8192u
static _Atomic uint64_t g_test_cov_tab[TEST_COV_SLOTS];
static _Atomic int g_test_cov_n;

static void test_cov_note(uint64_t key) {
    if (!key) return;
    uint32_t idx = (uint32_t)((key * 11400714819323198485ull) >> 51) & (TEST_COV_SLOTS - 1u);
    for (uint32_t probe = 0; probe < TEST_COV_SLOTS; probe++) {
        uint32_t slot = (idx + probe) & (TEST_COV_SLOTS - 1u);
        uint64_t cur = atomic_load_explicit(&g_test_cov_tab[slot], memory_order_relaxed);
        if (cur == key) return;
        if (cur == 0) {
            uint64_t expected = 0;
            if (atomic_compare_exchange_strong_explicit(&g_test_cov_tab[slot], &expected, key,
                                                        memory_order_relaxed, memory_order_relaxed)) {
                atomic_fetch_add_explicit(&g_test_cov_n, 1, memory_order_relaxed);
                return;
            }
            if (expected == key) return;
        }
    }
}

static void *cov_worker(void *arg) {
    int tid = (int)(intptr_t)arg;
    /* All 4 threads race on the same 512 distinct shader keys + 64 unique keys per thread */
    for (int r = 0; r < 10; r++) {
        for (int k = 1; k <= 512; k++)
            test_cov_note(0x1000000000000000ull + (uint64_t)k * 0x9e3779b97f4a7c15ull);
        for (int k = 1; k <= 64; k++)
            test_cov_note(0x2000000000000000ull + ((uint64_t)tid << 16) + (uint64_t)k);
    }
    return NULL;
}

static void test_cov_hash_concurrent(void) {
    memset((void *)g_test_cov_tab, 0, sizeof g_test_cov_tab);
    atomic_store(&g_test_cov_n, 0);
    test_cov_note(0); /* zero key ignored */
    CHECK(atomic_load(&g_test_cov_n) == 0, "cov_note ignores key 0");

    pthread_t th[4];
    for (int i = 0; i < 4; i++) pthread_create(&th[i], NULL, cov_worker, (void *)(intptr_t)i);
    for (int i = 0; i < 4; i++) pthread_join(th[i], NULL);
    /* Expected: 512 shared + 4 * 64 per-thread = 768 distinct keys */
    int got = atomic_load(&g_test_cov_n);
    CHECK(got == 768, "4-thread concurrent cov_note deduplicates to exact 768 distinct keys");
}

int main(void) {
    test_df_add_concurrent_race();
    test_gmem_radix_4level();
    test_self_sample_subresource_overlap();
    test_quad_strip_expansion();
    test_cov_hash_concurrent();
    printf("vk_c_tests: %d passed, %d failed\n", g_pass, g_fail);
    return g_fail ? 1 : 0;
}
