// SPDX-License-Identifier: GPL-3.0-or-later

// iDroid guest accessibility (AX) bridge daemon for automated UI testing.
//
// Runs inside iOS (arm64 / arm64e) only when explicitly enabled for testing. Dynamically loads
// libAccessibility, AXRuntime, and AccessibilityUtilities via dlopen/objc_msgSend (no private
// headers), enables application accessibility, queries the active foreground app and its
// AXElement tree, and serves normalized 0..1 JSON snapshots matching docs/ios-accessibility-bridge-design.md.
//
// Written in portable C99 + libobjc runtime calls so it builds both natively on macOS (Xcode
// iOS SDK) and cross-compiled on Linux with LLVM clang + ld64.lld.

#include <stdarg.h>
#include <stdbool.h>
#include <stddef.h>
#include <stdint.h>

#if defined(__APPLE__) && !defined(IDROID_CROSS_IOS)
#include <dlfcn.h>
#include <errno.h>
#include <fcntl.h>
#include <objc/message.h>
#include <objc/runtime.h>
#include <poll.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/time.h>
#include <sys/un.h>
#include <unistd.h>
#else
// Freestanding/minimal Apple ABI declarations for Linux cross-compilation to arm64-apple-ios.
typedef void *id;
typedef void *Class;
typedef void *SEL;
typedef long ssize_t;
typedef uint32_t mode_t;
typedef int32_t pid_t;
typedef uint32_t socklen_t;

#define RTLD_LAZY 1
#define RTLD_DEFAULT ((void *)-2)
#define O_RDONLY 0x0000
#define O_WRONLY 0x0001
#define O_CREAT 0x0200
#define O_TRUNC 0x0400
#define O_CLOEXEC 0x1000000
#define AF_UNIX 1
#define SOCK_STREAM 1
#define SIGPIPE 13
#define SIGINT 2
#define SIGTERM 15
#define SIG_IGN ((void (*)(int))1)
#define POLLIN 0x0001
#define EINTR 4
#define EEXIST 17

struct timeval {
  long tv_sec;
  int tv_usec;
};
struct pollfd {
  int fd;
  short events;
  short revents;
};
struct sockaddr {
  uint8_t sa_len;
  uint8_t sa_family;
  char sa_data[14];
};
struct sockaddr_un {
  uint8_t sun_len;
  uint8_t sun_family;
  char sun_path[104];
};
struct stat_minimal {
  uint8_t pad[144];
};

extern void *dlopen(const char *path, int mode);
extern void *dlsym(void *handle, const char *symbol);
extern const char *dlerror(void);
extern Class objc_getClass(const char *name);
extern SEL sel_registerName(const char *name);
extern void *objc_autoreleasePoolPush(void);
extern void objc_autoreleasePoolPop(void *pool);
extern void *class_getInstanceMethod(Class cls, SEL sel);
extern void *class_getClassMethod(Class cls, SEL sel);
extern Class object_getClass(id obj);
extern const char *class_getName(Class cls);
extern void objc_msgSend(void);

extern void *malloc(size_t n);
extern void *calloc(size_t n, size_t sz);
extern void *realloc(void *p, size_t n);
extern void free(void *p);
extern size_t strlen(const char *s);
extern int strcmp(const char *a, const char *b);
extern int strncmp(const char *a, const char *b, size_t n);
extern void *memcpy(void *dst, const void *src, size_t n);
extern void *memset(void *dst, int c, size_t n);
extern int snprintf(char *buf, size_t cap, const char *fmt, ...);
extern int printf(const char *fmt, ...);
extern int atoi(const char *s);
extern int open(const char *path, int flags, ...);
extern int close(int fd);
extern ssize_t read(int fd, void *buf, size_t n);
extern ssize_t write(int fd, const void *buf, size_t n);
extern int unlink(const char *path);
extern int rename(const char *oldpath, const char *newpath);
extern int mkdir(const char *path, mode_t mode);
extern int chmod(const char *path, mode_t mode);
extern int access(const char *path, int mode);
extern int socket(int domain, int type, int proto);
extern int bind(int fd, const struct sockaddr *addr, socklen_t len);
extern int listen(int fd, int backlog);
extern int accept(int fd, struct sockaddr *addr, socklen_t *len);
extern int poll(struct pollfd *fds, unsigned int nfds, int timeout);
extern int usleep(unsigned int usec);
extern int gettimeofday(struct timeval *tv, void *tz);
extern void (*signal(int sig, void (*handler)(int)))(int);
extern int *__error(void);
#define errno (*__error())
#endif

// Standard public UIKit UIAccessibilityTraits bitmask constants.
#define AX_TRAIT_BUTTON (1ULL << 0)
#define AX_TRAIT_LINK (1ULL << 1)
#define AX_TRAIT_IMAGE (1ULL << 2)
#define AX_TRAIT_SELECTED (1ULL << 3)
#define AX_TRAIT_KEYBOARD_KEY (1ULL << 5)
#define AX_TRAIT_STATIC_TEXT (1ULL << 6)
#define AX_TRAIT_NOT_ENABLED (1ULL << 8)
#define AX_TRAIT_SEARCH_FIELD (1ULL << 10)
#define AX_TRAIT_ADJUSTABLE (1ULL << 12)
#define AX_TRAIT_DIRECT_INTERACTION (1ULL << 13)
#define AX_TRAIT_TAB_BAR (1ULL << 15)
#define AX_TRAIT_HEADER (1ULL << 16)

// Limits to keep queries bounded on very long lists / complex pages.
#define MAX_NODES 512
#define MAX_DEPTH 24
#define DEFAULT_SCREEN_W 390.0
#define DEFAULT_SCREEN_H 844.0

#define DEFAULT_FLAG_PATH "/private/var/idroid/ax-bridge-enabled"
#define DEFAULT_SOCK_PATH "/private/var/idroid/ax.sock"
#define DEFAULT_HOME_READY "/private/var/idroid/home-ready"

typedef struct {
  double x;
  double y;
  double w;
  double h;
} AxRect;

// Typed objc_msgSend wrappers (safe under arm64 AAPCS64: AxRect returns in d0..d3).
static inline id msg_id(id obj, SEL s) {
  return ((id (*)(id, SEL))objc_msgSend)(obj, s);
}
static inline id msg_id_u64(id obj, SEL s, uint64_t a) {
  return ((id (*)(id, SEL, uint64_t))objc_msgSend)(obj, s, a);
}
static inline uint64_t msg_u64(id obj, SEL s) {
  return ((uint64_t (*)(id, SEL))objc_msgSend)(obj, s);
}
static inline int64_t msg_i64(id obj, SEL s) {
  return ((int64_t (*)(id, SEL))objc_msgSend)(obj, s);
}
static inline int msg_bool(id obj, SEL s) {
  return ((int (*)(id, SEL))objc_msgSend)(obj, s) != 0;
}
static inline const char *msg_cstr(id obj, SEL s) {
  return ((const char *(*)(id, SEL))objc_msgSend)(obj, s);
}
static inline AxRect msg_rect(id obj, SEL s) {
  return ((AxRect (*)(id, SEL))objc_msgSend)(obj, s);
}

static bool responds(id obj, SEL s) {
  if (!obj || !s) return false;
  Class c = object_getClass(obj);
  return c && class_getInstanceMethod(c, s) != NULL;
}

static const char *nsstring_utf8(id obj) {
  if (!obj) return "";
  static SEL s_utf8 = NULL;
  if (!s_utf8) s_utf8 = sel_registerName("UTF8String");
  if (!responds(obj, s_utf8)) return "";
  const char *s = msg_cstr(obj, s_utf8);
  return s ? s : "";
}

static uint64_t nsarray_count(id arr) {
  if (!arr) return 0;
  static SEL s_count = NULL;
  if (!s_count) s_count = sel_registerName("count");
  if (!responds(arr, s_count)) return 0;
  return msg_u64(arr, s_count);
}

static id nsarray_at(id arr, uint64_t idx) {
  static SEL s_at = NULL;
  if (!s_at) s_at = sel_registerName("objectAtIndex:");
  return msg_id_u64(arr, s_at, idx);
}

static int64_t now_ms(void) {
  struct timeval tv;
  if (gettimeofday(&tv, NULL) != 0) return 0;
  return (int64_t)tv.tv_sec * 1000LL + (int64_t)(tv.tv_usec / 1000);
}

// Growable UTF-8 buffer for JSON serialization.
typedef struct {
  char *data;
  size_t len;
  size_t cap;
  bool oom;
} StrBuf;

static void sb_init(StrBuf *b) {
  b->cap = 8192;
  b->data = (char *)malloc(b->cap);
  b->len = 0;
  b->oom = (b->data == NULL);
  if (b->data) b->data[0] = '\0';
}

static void sb_free(StrBuf *b) {
  free(b->data);
  b->data = NULL;
  b->len = b->cap = 0;
}

static void sb_reserve(StrBuf *b, size_t extra) {
  if (b->oom) return;
  if (b->len + extra + 1 <= b->cap) return;
  size_t ncap = b->cap ? b->cap * 2 : 8192;
  while (ncap < b->len + extra + 1) ncap *= 2;
  char *p = (char *)realloc(b->data, ncap);
  if (!p) {
    b->oom = true;
    return;
  }
  b->data = p;
  b->cap = ncap;
}

static void sb_puts(StrBuf *b, const char *s) {
  if (b->oom || !s) return;
  size_t n = strlen(s);
  sb_reserve(b, n);
  if (b->oom) return;
  memcpy(b->data + b->len, s, n);
  b->len += n;
  b->data[b->len] = '\0';
}

static void sb_putc(StrBuf *b, char c) {
  if (b->oom) return;
  sb_reserve(b, 1);
  if (b->oom) return;
  b->data[b->len++] = c;
  b->data[b->len] = '\0';
}

static void sb_json_str(StrBuf *b, const char *s) {
  sb_putc(b, '"');
  if (s) {
    for (const unsigned char *p = (const unsigned char *)s; *p; ++p) {
      unsigned char c = *p;
      if (c == '"') sb_puts(b, "\\\"");
      else if (c == '\\') sb_puts(b, "\\\\");
      else if (c == '\b') sb_puts(b, "\\b");
      else if (c == '\f') sb_puts(b, "\\f");
      else if (c == '\n') sb_puts(b, "\\n");
      else if (c == '\r') sb_puts(b, "\\r");
      else if (c == '\t') sb_puts(b, "\\t");
      else if (c < 0x20) {
        char esc[8];
        snprintf(esc, sizeof esc, "\\u%04x", (unsigned)c);
        sb_puts(b, esc);
      } else {
        sb_putc(b, (char)c);
      }
    }
  }
  sb_putc(b, '"');
}

// Snapshot node record collected during traversal.
typedef struct {
  int id;
  int parent_id;
  int first_child;
  int next_sibling;
  const char *role;
  char identifier[128];
  char label[256];
  char value[256];
  double x1, y1, x2, y2;
  bool clickable;
  bool scrollable;
  bool editable;
  bool enabled;
  bool selected;
  bool dangerous;
} AxNode;

typedef struct {
  AxNode nodes[MAX_NODES];
  int count;
  id visited[MAX_NODES];
  int visited_count;
  double screen_w;
  double screen_h;
  char bundle_id[160];
  char screen_title[160];
  int pid;
} Collector;

static void copy_str(char *dst, size_t cap, const char *src) {
  if (!cap) return;
  if (!src) {
    dst[0] = '\0';
    return;
  }
  size_t n = strlen(src);
  if (n >= cap) n = cap - 1;
  memcpy(dst, src, n);
  dst[n] = '\0';
}

static bool contains_ci(const char *hay, const char *needle) {
  if (!hay || !needle || !needle[0]) return false;
  size_t nlen = strlen(needle);
  for (const char *p = hay; *p; ++p) {
    size_t i = 0;
    while (i < nlen && p[i]) {
      unsigned char a = (unsigned char)p[i];
      unsigned char b = (unsigned char)needle[i];
      if (a >= 'A' && a <= 'Z') a = (unsigned char)(a + 32);
      if (b >= 'A' && b <= 'Z') b = (unsigned char)(b + 32);
      if (a != b) break;
      i++;
    }
    if (i == nlen) return true;
  }
  return false;
}

static bool is_dangerous_text(const char *s) {
  static const char *const kDanger[] = {
      "抹掉所有内容",
      "还原所有设置",
      "退出登录",
      "删除 app",
      "删除app",
      "erase all content",
      "reset all settings",
      "sign out",
      "delete app",
      "remove app",
      NULL,
  };
  for (int i = 0; kDanger[i]; ++i) {
    if (contains_ci(s, kDanger[i])) return true;
  }
  return false;
}

static double clamp01(double v) {
  if (v != v) return 0.0;
  if (v < 0.0) return 0.0;
  if (v > 1.0) return 1.0;
  return v;
}

static bool already_visited(Collector *c, id obj) {
  for (int i = 0; i < c->visited_count; ++i) {
    if (c->visited[i] == obj) return true;
  }
  if (c->visited_count < MAX_NODES) c->visited[c->visited_count++] = obj;
  return false;
}

static const char *role_from_traits(uint64_t traits, bool scrollable, bool editable) {
  if (traits & AX_TRAIT_SEARCH_FIELD) return "searchfield";
  if (editable) return "textfield";
  if (traits & AX_TRAIT_TAB_BAR) return "tab";
  if (traits & AX_TRAIT_LINK) return "link";
  if (traits & (AX_TRAIT_BUTTON | AX_TRAIT_KEYBOARD_KEY)) return "button";
  if (scrollable) return "scroll";
  if (traits & (AX_TRAIT_STATIC_TEXT | AX_TRAIT_HEADER)) return "text";
  return "container";
}

// Cached selectors for AXElement queries.
typedef struct {
  SEL systemWideElement;
  SEL elementWithAXUIElement;
  SEL currentApplications;
  SEL currentApplication;
  SEL visibleElements;
  SEL explorerElements;
  SEL children;
  SEL label;
  SEL value;
  SEL identifier;
  SEL traits;
  SEL frame;
  SEL bundleId;
  SEL processName;
  SEL isValid;
  SEL isTouchContainer;
  SEL isAccessibleWithTouch;
  SEL hasTextOperations;
  SEL isScrollable;
  SEL server;
  SEL focusedAppPID;
  SEL focusedApps;
} AxSels;

static AxSels g_sels;
static void *g_lib_ax = NULL;
static void *g_axrt = NULL;
static void *g_axutil = NULL;
static void (*g_cf_release)(void *) = NULL;
static volatile int g_stop = 0;
static bool g_ax_enabled = false;

static void init_selectors(void) {
  g_sels.systemWideElement = sel_registerName("systemWideElement");
  g_sels.elementWithAXUIElement = sel_registerName("elementWithAXUIElement:");
  g_sels.currentApplications = sel_registerName("currentApplications");
  g_sels.currentApplication = sel_registerName("currentApplication");
  g_sels.visibleElements = sel_registerName("visibleElements");
  g_sels.explorerElements = sel_registerName("explorerElements");
  g_sels.children = sel_registerName("children");
  g_sels.label = sel_registerName("label");
  g_sels.value = sel_registerName("value");
  g_sels.identifier = sel_registerName("identifier");
  g_sels.traits = sel_registerName("traits");
  g_sels.frame = sel_registerName("frame");
  g_sels.bundleId = sel_registerName("bundleId");
  g_sels.processName = sel_registerName("processName");
  g_sels.isValid = sel_registerName("isValid");
  g_sels.isTouchContainer = sel_registerName("isTouchContainer");
  g_sels.isAccessibleWithTouch = sel_registerName("isAccessibleWithTouch");
  g_sels.hasTextOperations = sel_registerName("hasTextOperations");
  g_sels.isScrollable = sel_registerName("isScrollable");
  g_sels.server = sel_registerName("server");
  g_sels.focusedAppPID = sel_registerName("focusedAppPID");
  g_sels.focusedApps = sel_registerName("focusedApps");
}

static bool load_frameworks(void) {
  g_lib_ax = dlopen("/usr/lib/libAccessibility.dylib", RTLD_LAZY);
  g_axrt = dlopen("/System/Library/PrivateFrameworks/AXRuntime.framework/AXRuntime", RTLD_LAZY);
  g_axutil = dlopen("/System/Library/PrivateFrameworks/AccessibilityUtilities.framework/AccessibilityUtilities", RTLD_LAZY);
  // CoreFoundation is already loaded by AXRuntime; resolve CFRelease via RTLD_DEFAULT
  // without calling dlopen("CoreFoundation").
  g_cf_release = (void (*)(void *))dlsym(RTLD_DEFAULT, "CFRelease");
  init_selectors();
  return g_axrt != NULL && objc_getClass("AXElement") != NULL;
}

static void enable_accessibility(void) {
  if (g_ax_enabled) return;
  if (g_lib_ax) {
    void (*set_enabled)(uint8_t) = (void (*)(uint8_t))dlsym(g_lib_ax, "_AXSApplicationAccessibilitySetEnabled");
    if (set_enabled) set_enabled(1);
    void (*set_auto)(uint8_t) = (void (*)(uint8_t))dlsym(g_lib_ax, "_AXSSetAutomationEnabled");
    if (set_auto) set_auto(1);
  }
  // Post Darwin notification via notify_post so already-running UIKit apps load their AX bundles.
  void *libsys = dlopen("/usr/lib/libSystem.B.dylib", RTLD_LAZY);
  uint32_t (*npost)(const char *) = libsys ? (uint32_t (*)(const char *))dlsym(libsys, "notify_post") : NULL;
  if (npost) {
    npost("com.apple.accessibility.application.status");
    npost("com.apple.accessibility.status");
  }
  g_ax_enabled = true;
}

static int add_node(Collector *c, int parent_idx, AxNode *tpl) {
  if (c->count >= MAX_NODES) return -1;
  int idx = c->count++;
  AxNode *dst = &c->nodes[idx];
  *dst = *tpl;
  dst->id = idx + 1;
  dst->parent_id = parent_idx >= 0 ? c->nodes[parent_idx].id : 0;
  dst->first_child = -1;
  dst->next_sibling = -1;
  if (parent_idx >= 0) {
    AxNode *p = &c->nodes[parent_idx];
    if (p->first_child < 0) {
      p->first_child = idx;
    } else {
      int cur = p->first_child;
      while (c->nodes[cur].next_sibling >= 0) cur = c->nodes[cur].next_sibling;
      c->nodes[cur].next_sibling = idx;
    }
  }
  return idx;
}

static void collect_element(Collector *c, id el, int parent_idx, int depth) {
  if (!el || depth > MAX_DEPTH || c->count >= MAX_NODES) return;
  if (already_visited(c, el)) return;
  if (responds(el, g_sels.isValid) && !msg_bool(el, g_sels.isValid)) return;

  AxRect f = {0, 0, 0, 0};
  if (responds(el, g_sels.frame)) f = msg_rect(el, g_sels.frame);

  double x1 = clamp01(f.x / c->screen_w);
  double y1 = clamp01(f.y / c->screen_h);
  double x2 = clamp01((f.x + f.w) / c->screen_w);
  double y2 = clamp01((f.y + f.h) / c->screen_h);
  bool has_area = (x2 > x1 + 0.001 && y2 > y1 + 0.001);

  const char *label = responds(el, g_sels.label) ? nsstring_utf8(msg_id(el, g_sels.label)) : "";
  const char *value = responds(el, g_sels.value) ? nsstring_utf8(msg_id(el, g_sels.value)) : "";
  const char *ident = responds(el, g_sels.identifier) ? nsstring_utf8(msg_id(el, g_sels.identifier)) : "";
  uint64_t traits = responds(el, g_sels.traits) ? msg_u64(el, g_sels.traits) : 0;

  bool editable = (traits & AX_TRAIT_SEARCH_FIELD) != 0
                  || (responds(el, g_sels.hasTextOperations) && msg_bool(el, g_sels.hasTextOperations));
  bool scrollable = (responds(el, g_sels.isScrollable) && msg_bool(el, g_sels.isScrollable))
                    || (traits & AX_TRAIT_ADJUSTABLE) != 0;
  bool enabled = (traits & AX_TRAIT_NOT_ENABLED) == 0;
  bool selected = (traits & AX_TRAIT_SELECTED) != 0;
  bool clickable = (traits & (AX_TRAIT_BUTTON | AX_TRAIT_LINK | AX_TRAIT_TAB_BAR | AX_TRAIT_KEYBOARD_KEY | AX_TRAIT_SEARCH_FIELD)) != 0
                   || editable;
  if (!clickable && has_area && (label[0] || ident[0])) {
    if (responds(el, g_sels.isAccessibleWithTouch) && msg_bool(el, g_sels.isAccessibleWithTouch)) {
      if ((traits & (AX_TRAIT_STATIC_TEXT | AX_TRAIT_HEADER)) == 0) clickable = true;
    } else if (strcmp(c->bundle_id, "com.apple.springboard") == 0
               && !scrollable && label[0]
               && (traits & (AX_TRAIT_STATIC_TEXT | AX_TRAIT_HEADER)) == 0
               && (x2 - x1) >= 0.08 && (x2 - x1) <= 0.35
               && (y2 - y1) >= 0.05 && (y2 - y1) <= 0.20) {
      // SpringBoard Home Screen app icons omit UIAccessibilityTraitButton.
      clickable = true;
    }
  }
  bool dangerous = is_dangerous_text(label) || is_dangerous_text(value) || is_dangerous_text(ident);

  int my_idx = parent_idx;
  bool dup_of_parent = false;
  if (has_area && parent_idx >= 0) {
    const AxNode *p = &c->nodes[parent_idx];
    double dx = (p->x1 > x1 ? p->x1 - x1 : x1 - p->x1) + (p->x2 > x2 ? p->x2 - x2 : x2 - p->x2);
    double dy = (p->y1 > y1 ? p->y1 - y1 : y1 - p->y1) + (p->y2 > y2 ? p->y2 - y2 : y2 - p->y2);
    if (dx < 0.002 && dy < 0.002
        && strcmp(p->label, label) == 0
        && strcmp(p->value, value) == 0
        && strcmp(p->identifier, ident) == 0) {
      dup_of_parent = true;
    }
  }
  if (has_area && !dup_of_parent) {
    AxNode node;
    memset(&node, 0, sizeof node);
    node.role = role_from_traits(traits, scrollable, editable);
    if (clickable && strcmp(node.role, "container") == 0) node.role = "button";
    copy_str(node.identifier, sizeof node.identifier, ident);
    copy_str(node.label, sizeof node.label, label);
    copy_str(node.value, sizeof node.value, value);
    node.x1 = x1;
    node.y1 = y1;
    node.x2 = x2;
    node.y2 = y2;
    node.clickable = clickable;
    node.scrollable = scrollable;
    node.editable = editable;
    node.enabled = enabled;
    node.selected = selected;
    node.dangerous = dangerous;
    int added = add_node(c, parent_idx, &node);
    if (added >= 0) my_idx = added;
  }

  // Prefer hierarchical children; if none at shallow levels, fall back to visible/explorer lists.
  id kids = responds(el, g_sels.children) ? msg_id(el, g_sels.children) : NULL;
  uint64_t nkids = nsarray_count(kids);
  if (nkids == 0 && depth <= 1) {
    id vis = responds(el, g_sels.visibleElements) ? msg_id(el, g_sels.visibleElements) : NULL;
    if (nsarray_count(vis) > 0) {
      kids = vis;
      nkids = nsarray_count(vis);
    } else {
      id exp = responds(el, g_sels.explorerElements) ? msg_id(el, g_sels.explorerElements) : NULL;
      if (nsarray_count(exp) > 0) {
        kids = exp;
        nkids = nsarray_count(exp);
      }
    }
  }
  for (uint64_t i = 0; i < nkids && c->count < MAX_NODES; ++i) {
    collect_element(c, nsarray_at(kids, i), my_idx, depth + 1);
  }
}

static void log_line(const char *msg);

static void log_ax_diag(void) {
  void *pool = objc_autoreleasePoolPush();
  char buf[256];
  uint8_t (*get_enabled)(void) = g_lib_ax ? (uint8_t (*)(void))dlsym(g_lib_ax, "_AXSApplicationAccessibilityEnabled") : NULL;
  uint8_t (*get_auto)(void) = g_lib_ax ? (uint8_t (*)(void))dlsym(g_lib_ax, "_AXSAutomationEnabled") : NULL;
  snprintf(buf, sizeof buf, "diag: axEnabled=%d autoEnabled=%d",
           get_enabled ? (int)get_enabled() : -1,
           get_auto ? (int)get_auto() : -1);
  log_line(buf);

  // Check which AX Mach services are registered in launchd's bootstrap namespace.
  void *libsys = dlopen("/usr/lib/libSystem.B.dylib", RTLD_LAZY);
  int (*bs_lookup)(uint32_t, const char *, uint32_t *) =
      libsys ? (int (*)(uint32_t, const char *, uint32_t *))dlsym(libsys, "bootstrap_look_up") : NULL;
  uint32_t *bs_port_ptr = libsys ? (uint32_t *)dlsym(libsys, "bootstrap_port") : NULL;
  if (bs_lookup && bs_port_ptr) {
    const char *svcs[] = {
        "com.apple.iphone.axserver-systemwide",
        "com.apple.accessibility.AXSpringBoardServer",
        "com.apple.accessibility.AXBackBoardServer",
        "com.apple.accessibility.gax.backboard",
        "com.apple.AccessibilityUIServer",
        "com.apple.springboard.services",
        NULL
    };
    for (int i = 0; svcs[i]; ++i) {
      uint32_t p = 0;
      int kr = bs_lookup(*bs_port_ptr, svcs[i], &p);
      snprintf(buf, sizeof buf, "diag: svc %s => kr=%d port=%u", svcs[i], kr, p);
      log_line(buf);
    }
  }

  int64_t t0 = now_ms();
  Class sb_cls = objc_getClass("AXSpringBoardServer");
  id sb = (sb_cls && class_getClassMethod(sb_cls, g_sels.server)) ? msg_id((id)sb_cls, g_sels.server) : NULL;
  int sb_pid = (sb && responds(sb, g_sels.focusedAppPID)) ? (int)msg_i64(sb, g_sels.focusedAppPID) : -1;
  id sb_apps = (sb && responds(sb, g_sels.focusedApps)) ? msg_id(sb, g_sels.focusedApps) : NULL;
  id sb_run = (sb && responds(sb, sel_registerName("runningAppProcesses")))
                  ? msg_id(sb, sel_registerName("runningAppProcesses"))
                  : NULL;
  snprintf(buf, sizeof buf, "diag: AXSpringBoardServer (%lldms) sb=%p pid=%d focusedApps=%llu running=%llu",
           (long long)(now_ms() - t0), (void *)sb, sb_pid,
           (unsigned long long)nsarray_count(sb_apps),
           (unsigned long long)nsarray_count(sb_run));
  log_line(buf);

  t0 = now_ms();
  void *(*create_sys)(void) = g_axrt ? (void *(*)(void))dlsym(g_axrt, "AXUIElementCreateSystemWide") : NULL;
  void *(*create_app)(int32_t) = g_axrt ? (void *(*)(int32_t))dlsym(g_axrt, "_AXUIElementCreateAppElementWithPid") : NULL;
  int32_t (*copy_attr)(void *, int32_t, void **) =
      g_axrt ? (int32_t (*)(void *, int32_t, void **))dlsym(g_axrt, "AXUIElementCopyAttributeValue") : NULL;
  int32_t (*at_pos)(void *, float, float, void **) =
      g_axrt ? (int32_t (*)(void *, float, float, void **))dlsym(g_axrt, "AXUIElementCopyElementAtPosition") : NULL;
  int32_t (*get_pid)(void *, int32_t *) =
      g_axrt ? (int32_t (*)(void *, int32_t *))dlsym(g_axrt, "AXUIElementGetPid") : NULL;
  snprintf(buf, sizeof buf, "diag: syms create_sys=%p create_app=%p copy_attr=%p",
           (void *)create_sys, (void *)create_app, (void *)copy_attr);
  log_line(buf);
  if (create_sys && at_pos) {
    void *sw = create_sys();
    void *hit = NULL;
    int32_t err = sw ? at_pos(sw, 200.0f, 400.0f, &hit) : -999;
    int32_t hpid = -1;
    if (hit && get_pid) get_pid(hit, &hpid);
    snprintf(buf, sizeof buf, "diag: AXUIElementCopyElementAtPosition (%lldms) sw=%p err=%d hit=%p pid=%d",
             (long long)(now_ms() - t0), sw, err, hit, hpid);
    log_line(buf);
    if (sw && copy_attr) {
      int32_t attrs[] = { 1000, 1001, 1002, 1100, 1101, 1102, 1500, 5000 };
      for (int i = 0; i < 8; ++i) {
        void *v = NULL;
        int32_t e = copy_attr(sw, attrs[i], &v);
        snprintf(buf, sizeof buf, "diag: sw attr %d => err=%d val=%p", attrs[i], e, v);
        log_line(buf);
      }
    }
  }

  t0 = now_ms();
  Class ax_cls = objc_getClass("AXElement");
  id sys = (ax_cls && class_getClassMethod(ax_cls, g_sels.systemWideElement))
               ? msg_id((id)ax_cls, g_sels.systemWideElement) : NULL;
  id cur_apps = (sys && responds(sys, g_sels.currentApplications)) ? msg_id(sys, g_sels.currentApplications) : NULL;
  id cur_app = (sys && responds(sys, g_sels.currentApplication)) ? msg_id(sys, g_sels.currentApplication) : NULL;
  id sb_el = (sys && responds(sys, sel_registerName("springBoardApplication")))
                 ? msg_id(sys, sel_registerName("springBoardApplication")) : NULL;
  id sys_el = (sys && responds(sys, sel_registerName("systemApplication")))
                 ? msg_id(sys, sel_registerName("systemApplication")) : NULL;
  snprintf(buf, sizeof buf, "diag: AXElement (%lldms) sys=%p curApps=%llu curApp=%p sbApp=%p sysApp=%p",
           (long long)(now_ms() - t0), (void *)sys,
           (unsigned long long)nsarray_count(cur_apps), (void *)cur_app, (void *)sb_el, (void *)sys_el);
  log_line(buf);
  id probe_el = cur_app ? cur_app : (sb_el ? sb_el : sys_el);
  if (probe_el) {
    const char *bid = responds(probe_el, g_sels.bundleId) ? nsstring_utf8(msg_id(probe_el, g_sels.bundleId)) : "";
    const char *pn = responds(probe_el, g_sels.processName) ? nsstring_utf8(msg_id(probe_el, g_sels.processName)) : "";
    uint64_t nvis = responds(probe_el, g_sels.visibleElements) ? nsarray_count(msg_id(probe_el, g_sels.visibleElements)) : 0;
    uint64_t nexp = responds(probe_el, g_sels.explorerElements) ? nsarray_count(msg_id(probe_el, g_sels.explorerElements)) : 0;
    uint64_t nch = responds(probe_el, g_sels.children) ? nsarray_count(msg_id(probe_el, g_sels.children)) : 0;
    id first_el = responds(probe_el, sel_registerName("firstElementInApplication"))
                      ? msg_id(probe_el, sel_registerName("firstElementInApplication")) : NULL;
    AxRect pf = responds(probe_el, g_sels.frame) ? msg_rect(probe_el, g_sels.frame) : (AxRect){0,0,0,0};
    snprintf(buf, sizeof buf, "diag: probeEl bid='%s' proc='%s' frame=[%.0f,%.0f,%.0f,%.0f] vis=%llu exp=%llu ch=%llu first=%p",
             bid, pn, pf.x, pf.y, pf.w, pf.h,
             (unsigned long long)nvis, (unsigned long long)nexp, (unsigned long long)nch, (void *)first_el);
    log_line(buf);
  }
  if (create_sys && copy_attr) {
    void *sw = create_sys();
    void *v1 = NULL, *v2 = NULL;
    if (sw && copy_attr(sw, 1001, &v1) == 0 && v1) {
      id desc = responds((id)v1, sel_registerName("description")) ? msg_id((id)v1, sel_registerName("description")) : NULL;
      snprintf(buf, sizeof buf, "diag: attr1001 class=%s desc=%.120s", class_getName(object_getClass((id)v1)), nsstring_utf8(desc));
      log_line(buf);
    }
    if (sw && copy_attr(sw, 1002, &v2) == 0 && v2) {
      id desc = responds((id)v2, sel_registerName("description")) ? msg_id((id)v2, sel_registerName("description")) : NULL;
      snprintf(buf, sizeof buf, "diag: attr1002 class=%s desc=%.120s", class_getName(object_getClass((id)v2)), nsstring_utf8(desc));
      log_line(buf);
    }
  }
  objc_autoreleasePoolPop(pool);
}

static void capture_snapshot(uint64_t seq, StrBuf *out) {
  void *pool = objc_autoreleasePoolPush();
  Collector *c = (Collector *)calloc(1, sizeof(Collector));
  if (!c) {
    objc_autoreleasePoolPop(pool);
    return;
  }
  c->screen_w = DEFAULT_SCREEN_W;
  c->screen_h = DEFAULT_SCREEN_H;

  Class ax_cls = objc_getClass("AXElement");
  id sys = (ax_cls && class_getClassMethod(ax_cls, g_sels.systemWideElement))
               ? msg_id((id)ax_cls, g_sels.systemWideElement)
               : NULL;

  void *(*create_sys)(void) = g_axrt ? (void *(*)(void))dlsym(g_axrt, "AXUIElementCreateSystemWide") : NULL;
  void *(*create_app_pid)(int32_t) = g_axrt ? (void *(*)(int32_t))dlsym(g_axrt, "_AXUIElementCreateAppElementWithPid") : NULL;
  int32_t (*set_timeout)(void *, float) =
      g_axrt ? (int32_t (*)(void *, float))dlsym(g_axrt, "AXUIElementSetMessagingTimeout") : NULL;
  int32_t (*copy_attr)(void *, int32_t, void **) =
      g_axrt ? (int32_t (*)(void *, int32_t, void **))dlsym(g_axrt, "AXUIElementCopyAttributeValue") : NULL;
  int32_t (*at_pos)(void *, float, float, void **) =
      g_axrt ? (int32_t (*)(void *, float, float, void **))dlsym(g_axrt, "AXUIElementCopyElementAtPosition") : NULL;
  int32_t (*get_pid)(void *, int32_t *) =
      g_axrt ? (int32_t (*)(void *, int32_t *))dlsym(g_axrt, "AXUIElementGetPid") : NULL;

  id app_list[4];
  int app_count = 0;
  // Owned CoreFoundation Create/Copy references to release once AXElement wrappers finish.
  void *owned_refs[16];
  int owned_count = 0;

  // Primary path on iOS 27: hit-test the center of the screen to identify the active foreground
  // application PID (attr 1000 often points at SpringBoard's status bar even when another app is up).
  if (create_sys && ax_cls && class_getClassMethod(ax_cls, g_sels.elementWithAXUIElement)) {
    void *sw = create_sys();
    if (sw) {
      if (owned_count < 16) owned_refs[owned_count++] = sw;
      if (set_timeout) set_timeout(sw, 0.5f);
    }
    int32_t seen_pids[4] = {0, 0, 0, 0};
    int seen_count = 0;

    if (sw && at_pos && create_app_pid && get_pid) {
      const float probe_x[3] = {195.0f, 195.0f, 100.0f};
      const float probe_y[3] = {422.0f, 600.0f, 300.0f};
      for (int p = 0; p < 3 && app_count < 1; ++p) {
        void *hit = NULL;
        int32_t hpid = 0;
        int32_t err = at_pos(sw, probe_x[p], probe_y[p], &hit);
        if (hit && owned_count < 16) owned_refs[owned_count++] = hit;
        if (err == 0 && hit && get_pid(hit, &hpid) == 0 && hpid > 0) {
          bool dup = false;
          for (int j = 0; j < seen_count; ++j) {
            if (seen_pids[j] == hpid) dup = true;
          }
          if (!dup) {
            seen_pids[seen_count++] = hpid;
            if (c->pid == 0) c->pid = hpid;
            void *app_ref = create_app_pid(hpid);
            if (app_ref) {
              if (owned_count < 16) owned_refs[owned_count++] = app_ref;
              if (set_timeout) set_timeout(app_ref, 0.5f);
              id el = msg_id_u64((id)ax_cls, g_sels.elementWithAXUIElement, (uint64_t)(uintptr_t)app_ref);
              if (el) app_list[app_count++] = el;
            }
          }
        }
      }
    }

    // Fallback to system-wide attribute 1000 (focused application AXUIElementRef).
    if (app_count == 0 && sw && copy_attr) {
      void *focused_ref = NULL;
      int32_t err = copy_attr(sw, 1000, &focused_ref);
      if (focused_ref && owned_count < 16) owned_refs[owned_count++] = focused_ref;
      if (err == 0 && focused_ref) {
        if (set_timeout) set_timeout(focused_ref, 0.5f);
        int32_t fpid = 0;
        if (get_pid && get_pid(focused_ref, &fpid) == 0 && fpid > 0) c->pid = fpid;
        id el = msg_id_u64((id)ax_cls, g_sels.elementWithAXUIElement, (uint64_t)(uintptr_t)focused_ref);
        if (el) app_list[app_count++] = el;
      }
    }
  }

  // Fallback to AXElement high-level getters (currentApplications / currentApplication / SpringBoard).
  if (app_count == 0 && sys && responds(sys, g_sels.currentApplications)) {
    id apps = msg_id(sys, g_sels.currentApplications);
    uint64_t n = nsarray_count(apps);
    for (uint64_t i = 0; i < n && app_count < 4; ++i) {
      id el = nsarray_at(apps, i);
      if (el) app_list[app_count++] = el;
    }
  }
  if (app_count == 0 && sys && responds(sys, g_sels.currentApplication)) {
    id el = msg_id(sys, g_sels.currentApplication);
    if (el) app_list[app_count++] = el;
  }
  if (app_count == 0 && sys && responds(sys, sel_registerName("springBoardApplication"))) {
    id el = msg_id(sys, sel_registerName("springBoardApplication"));
    if (el) app_list[app_count++] = el;
  }

  // Determine screen logical dimensions from the first valid application frame (or system frame).
  if (sys && responds(sys, g_sels.frame)) {
    AxRect sf = msg_rect(sys, g_sels.frame);
    if (sf.w >= 100.0 && sf.h >= 100.0) {
      c->screen_w = sf.w;
      c->screen_h = sf.h;
    }
  }
  for (int i = 0; i < app_count; ++i) {
    id app = app_list[i];
    if (!app) continue;
    if (responds(app, g_sels.frame)) {
      AxRect af = msg_rect(app, g_sels.frame);
      if (af.w >= 100.0 && af.h >= 100.0) {
        c->screen_w = af.w;
        c->screen_h = af.h;
        break;
      }
    }
  }

  for (int i = 0; i < app_count && c->count < MAX_NODES; ++i) {
    id app = app_list[i];
    if (!app) continue;
    const char *bid = responds(app, g_sels.bundleId) ? nsstring_utf8(msg_id(app, g_sels.bundleId)) : "";
    const char *pname = responds(app, g_sels.processName) ? nsstring_utf8(msg_id(app, g_sels.processName)) : "";
    const char *alabel = responds(app, g_sels.label) ? nsstring_utf8(msg_id(app, g_sels.label)) : "";
    if (!c->bundle_id[0] && bid[0]) copy_str(c->bundle_id, sizeof c->bundle_id, bid);
    if (!c->screen_title[0]) {
      copy_str(c->screen_title, sizeof c->screen_title, alabel[0] ? alabel : pname);
    }

    // Create a root container node for each active application so children have a stable parent.
    AxNode root;
    memset(&root, 0, sizeof root);
    root.role = "container";
    copy_str(root.identifier, sizeof root.identifier, bid[0] ? bid : (pname[0] ? pname : "AppRoot"));
    copy_str(root.label, sizeof root.label, "");
    root.x1 = 0.0;
    root.y1 = 0.0;
    root.x2 = 1.0;
    root.y2 = 1.0;
    root.scrollable = true;
    root.enabled = true;
    int root_idx = add_node(c, -1, &root);

    // Collect children first (fuller hierarchy, e.g. SpringBoard icons & UIKit windows),
    // falling back to visibleElements / explorerElements when children is empty.
    id kids = responds(app, g_sels.children) ? msg_id(app, g_sels.children) : NULL;
    uint64_t nkids = nsarray_count(kids);
    if (nkids == 0) {
      kids = responds(app, g_sels.visibleElements) ? msg_id(app, g_sels.visibleElements) : NULL;
      nkids = nsarray_count(kids);
    }
    if (nkids == 0) {
      kids = responds(app, g_sels.explorerElements) ? msg_id(app, g_sels.explorerElements) : NULL;
      nkids = nsarray_count(kids);
    }
    for (uint64_t k = 0; k < nkids && c->count < MAX_NODES; ++k) {
      collect_element(c, nsarray_at(kids, k), root_idx, 1);
    }
  }

  // Serialize JSON matching docs/ios-accessibility-bridge-design.md Section 5.1.
  char num[128];
  sb_puts(out, "{\"seq\":");
  snprintf(num, sizeof num, "%llu", (unsigned long long)seq);
  sb_puts(out, num);
  sb_puts(out, ",\"timestampMs\":");
  snprintf(num, sizeof num, "%lld", (long long)now_ms());
  sb_puts(out, num);
  sb_puts(out, ",\"pid\":");
  snprintf(num, sizeof num, "%d", c->pid);
  sb_puts(out, num);
  sb_puts(out, ",\"screen\":[");
  snprintf(num, sizeof num, "%.1f,%.1f", c->screen_w, c->screen_h);
  sb_puts(out, num);
  sb_puts(out, "],\"bundleId\":");
  sb_json_str(out, c->bundle_id);
  sb_puts(out, ",\"screenTitle\":");
  sb_json_str(out, c->screen_title);
  sb_puts(out, ",\"nodes\":[");
  for (int i = 0; i < c->count; ++i) {
    const AxNode *n = &c->nodes[i];
    if (i > 0) sb_putc(out, ',');
    sb_puts(out, "{\"id\":");
    snprintf(num, sizeof num, "%d,\"parentId\":%d,\"children\":[", n->id, n->parent_id);
    sb_puts(out, num);
    int first = 1;
    for (int ch = n->first_child; ch >= 0; ch = c->nodes[ch].next_sibling) {
      if (!first) sb_putc(out, ',');
      first = 0;
      snprintf(num, sizeof num, "%d", c->nodes[ch].id);
      sb_puts(out, num);
    }
    sb_puts(out, "],\"role\":");
    sb_json_str(out, n->role);
    sb_puts(out, ",\"identifier\":");
    sb_json_str(out, n->identifier);
    sb_puts(out, ",\"label\":");
    sb_json_str(out, n->label);
    sb_puts(out, ",\"value\":");
    sb_json_str(out, n->value);
    sb_puts(out, ",\"rect\":[");
    snprintf(num, sizeof num, "%.4f,%.4f,%.4f,%.4f", n->x1, n->y1, n->x2, n->y2);
    sb_puts(out, num);
    sb_puts(out, "],\"clickable\":");
    sb_puts(out, n->clickable ? "true" : "false");
    sb_puts(out, ",\"scrollable\":");
    sb_puts(out, n->scrollable ? "true" : "false");
    sb_puts(out, ",\"editable\":");
    sb_puts(out, n->editable ? "true" : "false");
    sb_puts(out, ",\"enabled\":");
    sb_puts(out, n->enabled ? "true" : "false");
    sb_puts(out, ",\"selected\":");
    sb_puts(out, n->selected ? "true" : "false");
    sb_puts(out, ",\"dangerous\":");
    sb_puts(out, n->dangerous ? "true" : "false");
    sb_putc(out, '}');
  }
  sb_puts(out, "]}\n");

  free(c);
  objc_autoreleasePoolPop(pool);
  if (g_cf_release) {
    for (int i = 0; i < owned_count; ++i) {
      if (owned_refs[i]) g_cf_release(owned_refs[i]);
    }
  }
}

static bool write_all(int fd, const char *buf, size_t len) {
  size_t off = 0;
  while (off < len) {
    ssize_t n = write(fd, buf + off, len - off);
    if (n < 0) {
      if (errno == EINTR) continue;
      return false;
    }
    if (n == 0) return false;
    off += (size_t)n;
  }
  return true;
}

static bool write_file_atomic(const char *path, const char *data, size_t len) {
  char tmp[512];
  snprintf(tmp, sizeof tmp, "%s.tmp", path);
  int fd = open(tmp, O_WRONLY | O_CREAT | O_TRUNC | O_CLOEXEC, 0644);
  if (fd < 0) return false;
  bool ok = write_all(fd, data, len);
  if (close(fd) != 0) ok = false;
  if (!ok) {
    unlink(tmp);
    return false;
  }
  return rename(tmp, path) == 0;
}

static int listen_unix(const char *path) {
  mkdir("/private/var/idroid", 0755);
  unlink(path);
  int fd = socket(AF_UNIX, SOCK_STREAM, 0);
  if (fd < 0) return -1;
  struct sockaddr_un addr;
  memset(&addr, 0, sizeof addr);
  addr.sun_family = AF_UNIX;
  copy_str(addr.sun_path, sizeof addr.sun_path, path);
  addr.sun_len = (uint8_t)(2 + strlen(addr.sun_path) + 1);
  if (bind(fd, (const struct sockaddr *)&addr, sizeof addr) != 0) {
    close(fd);
    return -1;
  }
  chmod(path, 0666);
  if (listen(fd, 8) != 0) {
    close(fd);
    unlink(path);
    return -1;
  }
  return fd;
}

static void on_term(int sig) {
  (void)sig;
  g_stop = 1;
}

static void log_line(const char *msg) {
  if (!msg) return;
  char line[256];
  int n = snprintf(line, sizeof line, "[axbridge %lld] %s\n", (long long)now_ms(), msg);
  if (n > 0) {
    size_t len = (size_t)n < sizeof line ? (size_t)n : sizeof line - 1;
    write_all(2, line, len);
  }
}

int main(int argc, char **argv) {
  bool once = false;
  bool diag = false;
  bool force_enable = false;
  bool wait_home = true;
  int poll_ms = 0;
  int delay_ms = 0;
  const char *sock_path = DEFAULT_SOCK_PATH;
  const char *out_path = NULL;
  const char *flag_path = DEFAULT_FLAG_PATH;

  for (int i = 1; i < argc; ++i) {
    if (strcmp(argv[i], "--once") == 0) {
      once = true;
      wait_home = false;
    } else if (strcmp(argv[i], "--diag") == 0) diag = true;
    else if (strcmp(argv[i], "--enable") == 0) force_enable = true;
    else if (strcmp(argv[i], "--no-wait-home") == 0) wait_home = false;
    else if (strcmp(argv[i], "--socket") == 0 && i + 1 < argc) sock_path = argv[++i];
    else if (strcmp(argv[i], "--out") == 0 && i + 1 < argc) out_path = argv[++i];
    else if (strcmp(argv[i], "--flag") == 0 && i + 1 < argc) flag_path = argv[++i];
    else if (strcmp(argv[i], "--poll-ms") == 0 && i + 1 < argc) poll_ms = atoi(argv[++i]);
    else if (strcmp(argv[i], "--delay-ms") == 0 && i + 1 < argc) delay_ms = atoi(argv[++i]);
  }

  signal(SIGPIPE, SIG_IGN);
  signal(SIGINT, on_term);
  signal(SIGTERM, on_term);

  // Strictly opt-in (for both daemon and --once modes): if invoked without --enable and
  // without the opt-in flag file, exit immediately before loading any AX frameworks so
  // regular users incur zero overhead.
  if (!force_enable && access(flag_path, 0) != 0) {
    return 0;
  }
  if (!once && wait_home) {
    log_line("waiting for /private/var/idroid/home-ready");
    while (!g_stop && access(DEFAULT_HOME_READY, 0) != 0) {
      usleep(500000u);
    }
    if (g_stop) return 0;
    log_line("home-ready detected");
    // Re-check opt-in flag in case it was removed during boot.
    if (!force_enable && access(flag_path, 0) != 0) {
      return 0;
    }
  }

  if (delay_ms > 0) usleep((unsigned int)delay_ms * 1000u);

  log_line("loading AX frameworks");
  if (!load_frameworks()) {
    log_line("failed to load AXRuntime/AXElement");
    return 1;
  }

  if (once) {
    enable_accessibility();
    if (diag) log_ax_diag();
    // Give already-running UIKit apps a brief moment after first activation.
    usleep(300000u);
    StrBuf sb;
    sb_init(&sb);
    capture_snapshot(1, &sb);
    if (!sb.oom) {
      if (out_path) write_file_atomic(out_path, sb.data, sb.len);
      else write_all(1, sb.data, sb.len);
    }
    sb_free(&sb);
    return 0;
  }

  log_line("enabling application accessibility");
  enable_accessibility();
  usleep(500000u);
  if (diag) log_ax_diag();
  int lfd = listen_unix(sock_path);
  log_line(lfd >= 0 ? "listening on unix socket" : "unix socket listen failed");
  uint64_t seq = 0;

  while (!g_stop) {
    if (poll_ms > 0 && out_path) {
      StrBuf sb;
      sb_init(&sb);
      capture_snapshot(++seq, &sb);
      if (!sb.oom) {
        bool wrote = write_file_atomic(out_path, sb.data, sb.len);
        if (seq <= 3 || (seq % 20 == 0)) {
          char info[128];
          snprintf(info, sizeof info, "snapshot seq=%llu bytes=%zu wrote=%d",
                   (unsigned long long)seq, sb.len, wrote ? 1 : 0);
          log_line(info);
        }
      }
      sb_free(&sb);
    }
    if (lfd >= 0) {
      struct pollfd p;
      p.fd = lfd;
      p.events = POLLIN;
      p.revents = 0;
      int timeout = (poll_ms > 0 && out_path) ? poll_ms : 500;
      int r = poll(&p, 1, timeout);
      if (r > 0 && (p.revents & POLLIN)) {
        int cfd = accept(lfd, NULL, NULL);
        if (cfd >= 0) {
          StrBuf sb;
          sb_init(&sb);
          capture_snapshot(++seq, &sb);
          if (!sb.oom) write_all(cfd, sb.data, sb.len);
          sb_free(&sb);
          close(cfd);
        }
      }
    } else {
      usleep((unsigned int)(poll_ms > 0 ? poll_ms : 500) * 1000u);
    }
  }

  if (lfd >= 0) {
    close(lfd);
    unlink(sock_path);
  }
  return 0;
}
