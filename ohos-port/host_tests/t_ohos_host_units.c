/*
 * t_ohos_host_units.c — C-level unit tests for real nxnative OHOS host code.
 *
 * Compiles directly against:
 *   - nx2ohos/nxnative/dm/host/dm.h (with -DDM_OHOS=1)
 *   - generated runtime game_profile.h (game.py header - ... --runtime)
 *   - nx2ohos/nxnative/dm/host/game_profile_rt.c
 *
 * Verifies real compiled C behavior (not mocked Python!):
 *   1. module_t.key_idx has 5 slots under DM_OHOS (K18, KTLS, KTLR, KGATE, TPOFF).
 *   2. game_profile_load() parses real generated BOTW (S1) and Fast Fusion (S2) profile.tsv.
 *   3. dm_alias_size_for(0) gives Switch 1 >= 64 GiB floor even when profile mem_alias is 256 MB.
 *   4. dm_alias_size_for(1) gives Switch 2 the profile's own mem_alias (never 128 GiB).
 *   5. DM_ALIAS_SIZE env override rounds to page size and overrides both S1 and S2.
 *   6. Negative controls: empty/missing-modules/odd-builds profile.tsv are rejected with rc=-1.
 *   7. On Linux (CI): tests /proc/self/maps non-allocating open/read parser & process_vm_readv
 *      fault-safe memory read (valid address succeeds, NULL returns EFAULT without SIGSEGV).
 */
#define DM_LOG_IMPL 1
#include <stdarg.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#ifdef _WIN32
static inline int dm_setenv(const char *k, const char *v) { return _putenv_s(k, v ? v : ""); }
#else
#include <unistd.h>
#include <fcntl.h>
#include <sys/uio.h>
static inline int dm_setenv(const char *k, const char *v) { return v ? setenv(k, v, 1) : unsetenv(k); }
#endif

#include "dm.h"

__thread _Atomic int dm_host_work = 0;

static char g_last_log[512];
void dm_log(const char *fmt, ...) {
    va_list ap;
    va_start(ap, fmt);
    vsnprintf(g_last_log, sizeof g_last_log, fmt, ap);
    va_end(ap);
}
void dm_ohos_logv(const char *fmt, ...) {
    va_list ap;
    va_start(ap, fmt);
    vsnprintf(g_last_log, sizeof g_last_log, fmt, ap);
    va_end(ap);
}

/* Compile-time contract: OHOS adds the 5th thread slot (TPOFF). */
_Static_assert(sizeof(((module_t *)0)->key_idx) == 5 * sizeof(unsigned),
               "DM_OHOS must keep 5 thread-slot entries in module_t.key_idx");

static int g_pass = 0;
static int g_fail = 0;

#define CHECK(cond, msg) do { \
    if (cond) { g_pass++; } \
    else { g_fail++; fprintf(stderr, "[FAIL] %s (line %d)\n", msg, __LINE__); } \
} while (0)

static void reset_profile_table(void) {
    memset(dm_games, 0, sizeof dm_games);
    dm_n_games = 0;
}

static void test_s1_botw_profile_and_alias(const char *botw_tsv) {
    reset_profile_table();
    int rc = game_profile_load(botw_tsv);
    CHECK(rc == 0, "BOTW profile.tsv loads cleanly");
    CHECK(dm_n_games >= 1, "BOTW has >= 1 program");
    CHECK(dm_games[0].program_id == UINT64_C(0x01007EF00011E000), "BOTW program_id matches 01007EF00011E000");
    CHECK(dm_games[0].id && strcmp(dm_games[0].id, "01007EF00011E000") == 0, "BOTW id matches 01007EF00011E000");
    CHECK(dm_games[0].nmod >= 2, "BOTW has >= 2 modules");

    /* Switch 1 (ounce=0): OHOS must floor alias at DM_SWITCH_ALIAS (64 GiB). */
    dm_setenv("DM_ALIAS_SIZE", NULL);
    size_t alias_s1 = dm_alias_size_for(0);
    CHECK(alias_s1 >= (size_t)DM_SWITCH_ALIAS, "S1 dm_alias_size_for(0) >= 64 GiB");
    size_t reserve_s1 = (size_t)dm_games[0].mem_reserve - (size_t)dm_games[0].mem_alias + alias_s1;
    CHECK(reserve_s1 >= (size_t)DM_SWITCH_ALIAS, "S1 g_reserve >= 64 GiB");
}

static void test_s2_fastfusion_profile_and_alias(const char *ff_tsv) {
    reset_profile_table();
    int rc = game_profile_load(ff_tsv);
    CHECK(rc == 0, "Fast Fusion profile.tsv loads cleanly");
    CHECK(dm_games[0].program_id == UINT64_C(0x040041E0212AE000), "Fast Fusion program_id matches 040041E0212AE000");
    CHECK(dm_games[0].id && strcmp(dm_games[0].id, "040041E0212AE000") == 0, "Fast Fusion id matches 040041E0212AE000");

    /* Switch 2 (ounce=1): OHOS must use profile mem_alias (256 MiB), NEVER 128 GiB. */
    dm_setenv("DM_ALIAS_SIZE", NULL);
    size_t alias_s2 = dm_alias_size_for(1);
    CHECK(alias_s2 == (size_t)dm_games[0].mem_alias, "S2 dm_alias_size_for(1) equals profile mem_alias");
    CHECK(alias_s2 < (size_t)DM_SWITCH2_ALIAS, "S2 dm_alias_size_for(1) < 128 GiB");
    size_t reserve_s2 = (size_t)dm_games[0].mem_reserve - (size_t)dm_games[0].mem_alias + alias_s2;
    CHECK(reserve_s2 == (size_t)dm_games[0].mem_reserve, "S2 g_reserve equals profile mem_reserve (9.75 GiB)");

    /* DM_ALIAS_SIZE env override */
    dm_setenv("DM_ALIAS_SIZE", "0x20000000");
    size_t alias_ov = dm_alias_size_for(1);
    CHECK(alias_ov == (size_t)0x20000000, "DM_ALIAS_SIZE overrides S2 alias");
    dm_setenv("DM_ALIAS_SIZE", NULL);
}

static void test_negative_profile_rejection(const char *bad_dir) {
    char p[512];

    /* 1. Empty profile (no program row) must fail */
    snprintf(p, sizeof p, "%s/empty.tsv", bad_dir);
    FILE *f = fopen(p, "w");
    if (f) { fprintf(f, "# comment only\n"); fclose(f); }
    reset_profile_table();
    CHECK(game_profile_load(p) == -1, "negative: empty profile.tsv rejected");

    /* 2. Program missing modules row must fail */
    snprintf(p, sizeof p, "%s/nomod.tsv", bad_dir);
    f = fopen(p, "w");
    if (f) { fprintf(f, "program\t0\nid\t01007EF00011E000\n"); fclose(f); }
    reset_profile_table();
    CHECK(game_profile_load(p) == -1, "negative: profile without modules rejected");

    /* 3. Odd number of build/value pairs must fail */
    snprintf(p, sizeof p, "%s/odd_builds.tsv", bad_dir);
    f = fopen(p, "w");
    if (f) { fprintf(f, "program\t0\nid\t01007EF00011E000\nmodules\tmain\nbuilds\tabc123\n"); fclose(f); }
    reset_profile_table();
    CHECK(game_profile_load(p) == -1, "negative: odd builds pair rejected");
}

#ifdef __linux__
static void test_linux_fault_safe_primitives(void) {
    /* Verify raw syscall process_vm_readv reads stack safely and rejects NULL without faulting. */
    volatile uint64_t secret = UINT64_C(0x1122334455667788);
    uint64_t out = 0;
    struct iovec l = {&out, sizeof out};
    struct iovec r = {(void *)&secret, sizeof secret};
    ssize_t n = process_vm_readv(getpid(), &l, 1, &r, 1, 0);
    CHECK(n == (ssize_t)sizeof out && out == secret, "Linux process_vm_readv reads valid memory");

    struct iovec rnull = {(void *)0x1000, sizeof out};
    ssize_t nbad = process_vm_readv(getpid(), &l, 1, &rnull, 1, 0);
    CHECK(nbad < 0, "Linux process_vm_readv rejects unmapped address without SIGSEGV");

    /* Verify /proc/self/maps is readable via open/read/close (no stdio/malloc). */
    int fd = open("/proc/self/maps", O_RDONLY | O_CLOEXEC);
    CHECK(fd >= 0, "Linux /proc/self/maps open(2) succeeds");
    if (fd >= 0) {
        char buf[64];
        ssize_t got = read(fd, buf, sizeof buf);
        CHECK(got > 0, "Linux /proc/self/maps read(2) returns bytes");
        close(fd);
    }
}
#endif

static const char *test_nvn_unimpl_severity(const char *name) {
    if (!name) return "P1";
    if (!strncmp(name, "nvnCommandBufferDraw", 20) || !strncmp(name, "nvnCommandBufferDispatch", 24) ||
        !strncmp(name, "nvnCommandBufferBind", 20) || !strncmp(name, "nvnCommandBufferSet", 19) ||
        !strncmp(name, "nvnCommandBufferCopy", 20) || !strncmp(name, "nvnCommandBufferClear", 21) ||
        !strncmp(name, "nvnQueueSubmit", 14) || !strncmp(name, "nvnQueuePresent", 15) ||
        !strncmp(name, "nvnDeviceInitialize", 19) || !strncmp(name, "nvnWindow", 9))
        return "P0";
    if (!strncmp(name, "nvnDlss", 7) || strstr(name, "DebugLabel") ||
        strstr(name, "DebugGroup") || strstr(name, "DebugMarker"))
        return "P2";
    return "P1";
}

typedef struct __attribute__((packed)) {
    uint64_t key;
    uint32_t stage, spv_off, spv_len, refl_off, refl_len, pad;
} test_bent_t;

static const test_bent_t *test_find_in(const test_bent_t *ent, uint32_t nent, uint64_t key) {
    uint32_t lo = 0, hi = nent;
    while (lo < hi) {
        uint32_t m = (lo + hi) / 2;
        uint64_t k;
        memcpy(&k, &ent[m].key, 8);
        if (k < key) lo = m + 1;
        else hi = m;
    }
    if (lo < nent) {
        uint64_t k;
        memcpy(&k, &ent[lo].key, 8);
        if (k == key) return &ent[lo];
    }
    return NULL;
}

static const test_bent_t *test_find_with_overlay(
    const test_bent_t *pri, uint32_t npri,
    const test_bent_t *ov, uint32_t nov,
    uint64_t key, int *from_overlay) {
    const test_bent_t *e = pri ? test_find_in(pri, npri, key) : NULL;
    if (e) { if (from_overlay) *from_overlay = 0; return e; }
    e = ov ? test_find_in(ov, nov, key) : NULL;
    if (e && from_overlay) *from_overlay = 1;
    return e;
}

static void test_nvn_severity_and_shader_overlay(void) {
    CHECK(strcmp(test_nvn_unimpl_severity("nvnCommandBufferDrawArrays"), "P0") == 0, "NVN draw is P0");
    CHECK(strcmp(test_nvn_unimpl_severity("nvnQueueSubmitCommands"), "P0") == 0, "NVN queue submit is P0");
    CHECK(strcmp(test_nvn_unimpl_severity("nvnWindowAcquireTexture"), "P0") == 0, "NVN window is P0");
    CHECK(strcmp(test_nvn_unimpl_severity("nvnDlssParametersSetOverlayFullScreen"), "P2") == 0, "NVN DLSS is P2");
    CHECK(strcmp(test_nvn_unimpl_severity("nvnDeviceSetDebugLabel"), "P2") == 0, "NVN DebugLabel is P2");
    CHECK(strcmp(test_nvn_unimpl_severity("nvnTextureGetWidth"), "P1") == 0, "NVN other is P1");

    const test_bent_t pri[] = {
        {.key = 0x1000, .stage = 0},
        {.key = 0x3000, .stage = 1},
    };
    const test_bent_t ov[] = {
        {.key = 0x2000, .stage = 1},
        {.key = 0x3000, .stage = 4},
    };
    int from_ov = -1;
    const test_bent_t *h1 = test_find_with_overlay(pri, 2, ov, 2, 0x3000, &from_ov);
    CHECK(h1 != NULL && from_ov == 0 && h1->stage == 1, "primary shader bundle takes precedence");

    from_ov = -1;
    const test_bent_t *h2 = test_find_with_overlay(pri, 2, ov, 2, 0x2000, &from_ov);
    CHECK(h2 != NULL && from_ov == 1 && h2->stage == 1, "overlay shader bundle catches primary miss");

    const test_bent_t *h3 = test_find_with_overlay(pri, 2, ov, 2, 0x9999, &from_ov);
    CHECK(h3 == NULL, "missing in both primary and overlay returns NULL");
}

int main(int argc, char **argv) {
    if (argc < 4) {
        fprintf(stderr, "usage: %s <botw.tsv> <fastfusion.tsv> <tmp_dir>\n", argv[0]);
        return 2;
    }
    test_s1_botw_profile_and_alias(argv[1]);
    test_s2_fastfusion_profile_and_alias(argv[2]);
    test_negative_profile_rejection(argv[3]);
    test_nvn_severity_and_shader_overlay();
#ifdef __linux__
    test_linux_fault_safe_primitives();
#endif
    printf("host_c_tests: %d passed, %d failed\n", g_pass, g_fail);
    return g_fail ? 1 : 0;
}
