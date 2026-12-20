/*
 * sandbox-vm-gpu-probe — Guest-side Venus readiness and isolation probe.
 *
 * Uses dlopen("libvulkan.so.1") so it compiles without vulkan-devel and runs
 * inside the microVM against libvulkan_virtio.so (Mesa Venus over virtio-gpu).
 *
 * Modes:
 *   (default)                  Initialize Venus, verify VK_DRIVER_ID_MESA_VENUS,
 *                              submit a command buffer and wait on its fence,
 *                              and print "GPU_READY <deviceName>" to stdout.
 *   --check-context-refusal    Probe virtio-gpu CONTEXT_INIT + EXECBUFFER for
 *                              VirGL (1), VirGL2 (2), and DRM (6) and report
 *                              GET_CAPS / param state.
 */
#define _GNU_SOURCE
#include <dlfcn.h>
#include <errno.h>
#include <fcntl.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/ioctl.h>
#include <unistd.h>

/* Minimal Vulkan 1.2 ABI definitions (stable C ABI across all loaders). */
typedef uint32_t VkFlags;
typedef uint32_t VkBool32;
typedef int32_t  VkResult;
typedef uint32_t VkStructureType;
typedef void *VkInstance;
typedef void *VkPhysicalDevice;
typedef void *VkDevice;
typedef void *VkQueue;
typedef uint64_t VkCommandPool;
typedef void *VkCommandBuffer;
typedef uint64_t VkFence;
typedef void (*PFN_vkVoidFunction)(void);

#define VK_SUCCESS 0
#define VK_API_VERSION_1_2 ((1U << 22) | (2U << 12))
#define VK_STRUCTURE_TYPE_APPLICATION_INFO 0
#define VK_STRUCTURE_TYPE_INSTANCE_CREATE_INFO 1
#define VK_STRUCTURE_TYPE_DEVICE_QUEUE_CREATE_INFO 2
#define VK_STRUCTURE_TYPE_DEVICE_CREATE_INFO 3
#define VK_STRUCTURE_TYPE_SUBMIT_INFO 4
#define VK_STRUCTURE_TYPE_FENCE_CREATE_INFO 8
#define VK_STRUCTURE_TYPE_COMMAND_POOL_CREATE_INFO 39
#define VK_STRUCTURE_TYPE_COMMAND_BUFFER_ALLOCATE_INFO 40
#define VK_STRUCTURE_TYPE_COMMAND_BUFFER_BEGIN_INFO 42
#define VK_STRUCTURE_TYPE_PHYSICAL_DEVICE_PROPERTIES_2 1000059001
#define VK_STRUCTURE_TYPE_PHYSICAL_DEVICE_DRIVER_PROPERTIES 1000196000
#define VK_DRIVER_ID_MESA_VENUS 22
#define VK_COMMAND_BUFFER_LEVEL_PRIMARY 0
#define VK_COMMAND_BUFFER_USAGE_ONE_TIME_SUBMIT_BIT 1

typedef struct {
    VkStructureType sType;
    const void *pNext;
    const char *pApplicationName;
    uint32_t applicationVersion;
    const char *pEngineName;
    uint32_t engineVersion;
    uint32_t apiVersion;
} VkApplicationInfo;

typedef struct {
    VkStructureType sType;
    const void *pNext;
    VkFlags flags;
    const VkApplicationInfo *pApplicationInfo;
    uint32_t enabledLayerCount;
    const char *const *ppEnabledLayerNames;
    uint32_t enabledExtensionCount;
    const char *const *ppEnabledExtensionNames;
} VkInstanceCreateInfo;

typedef struct {
    uint32_t apiVersion;
    uint32_t driverVersion;
    uint32_t vendorID;
    uint32_t deviceID;
    uint32_t deviceType;
    char deviceName[256];
    uint8_t pipelineCacheUUID[16];
    /* Remaining limits/sparseProperties padded generously for VkPhysicalDeviceProperties */
    uint8_t _pad[1024];
} VkPhysicalDevicePropertiesPadded;

typedef struct {
    VkStructureType sType;
    void *pNext;
    VkPhysicalDevicePropertiesPadded properties;
} VkPhysicalDeviceProperties2Padded;

typedef struct {
    VkStructureType sType;
    void *pNext;
    uint32_t driverID;
    char driverName[256];
    char driverInfo[256];
    uint8_t conformanceVersion[4];
} VkPhysicalDeviceDriverProperties;

typedef struct {
    VkStructureType sType;
    const void *pNext;
    VkFlags flags;
    uint32_t queueFamilyIndex;
    uint32_t queueCount;
    const float *pQueuePriorities;
} VkDeviceQueueCreateInfo;

typedef struct {
    VkStructureType sType;
    const void *pNext;
    VkFlags flags;
    uint32_t queueCreateInfoCount;
    const VkDeviceQueueCreateInfo *pQueueCreateInfos;
    uint32_t enabledLayerCount;
    const char *const *ppEnabledLayerNames;
    uint32_t enabledExtensionCount;
    const char *const *ppEnabledExtensionNames;
    const void *pEnabledFeatures;
} VkDeviceCreateInfo;

typedef struct {
    VkStructureType sType;
    const void *pNext;
    VkFlags flags;
    uint32_t queueFamilyIndex;
} VkCommandPoolCreateInfo;

typedef struct {
    VkStructureType sType;
    const void *pNext;
    VkCommandPool commandPool;
    uint32_t level;
    uint32_t commandBufferCount;
} VkCommandBufferAllocateInfo;

typedef struct {
    VkStructureType sType;
    const void *pNext;
    VkFlags flags;
    const void *pInheritanceInfo;
} VkCommandBufferBeginInfo;

typedef struct {
    VkStructureType sType;
    const void *pNext;
    uint32_t waitSemaphoreCount;
    const void *pWaitSemaphores;
    const uint32_t *pWaitDstStageMask;
    uint32_t commandBufferCount;
    const VkCommandBuffer *pCommandBuffers;
    uint32_t signalSemaphoreCount;
    const void *pSignalSemaphores;
} VkSubmitInfo;

typedef struct {
    VkStructureType sType;
    const void *pNext;
    VkFlags flags;
} VkFenceCreateInfo;

typedef PFN_vkVoidFunction (*PFN_vkGetInstanceProcAddr)(VkInstance, const char *);
typedef VkResult (*PFN_vkCreateInstance)(const VkInstanceCreateInfo *, const void *, VkInstance *);
typedef void (*PFN_vkDestroyInstance)(VkInstance, const void *);
typedef VkResult (*PFN_vkEnumeratePhysicalDevices)(VkInstance, uint32_t *, VkPhysicalDevice *);
typedef void (*PFN_vkGetPhysicalDeviceProperties2)(VkPhysicalDevice, VkPhysicalDeviceProperties2Padded *);
typedef VkResult (*PFN_vkCreateDevice)(VkPhysicalDevice, const VkDeviceCreateInfo *, const void *, VkDevice *);
typedef void (*PFN_vkDestroyDevice)(VkDevice, const void *);
typedef void (*PFN_vkGetDeviceQueue)(VkDevice, uint32_t, uint32_t, VkQueue *);
typedef VkResult (*PFN_vkCreateCommandPool)(VkDevice, const VkCommandPoolCreateInfo *, const void *, VkCommandPool *);
typedef void (*PFN_vkDestroyCommandPool)(VkDevice, VkCommandPool, const void *);
typedef VkResult (*PFN_vkAllocateCommandBuffers)(VkDevice, const VkCommandBufferAllocateInfo *, VkCommandBuffer *);
typedef VkResult (*PFN_vkBeginCommandBuffer)(VkCommandBuffer, const VkCommandBufferBeginInfo *);
typedef VkResult (*PFN_vkEndCommandBuffer)(VkCommandBuffer);
typedef VkResult (*PFN_vkCreateFence)(VkDevice, const VkFenceCreateInfo *, const void *, VkFence *);
typedef void (*PFN_vkDestroyFence)(VkDevice, VkFence, const void *);
typedef VkResult (*PFN_vkQueueSubmit)(VkQueue, uint32_t, const VkSubmitInfo *, VkFence);
typedef VkResult (*PFN_vkWaitForFences)(VkDevice, uint32_t, const VkFence *, VkBool32, uint64_t);
typedef VkResult (*PFN_vkQueueWaitIdle)(VkQueue);

static int probe_venus_submit(void) {
    /* Force Mesa virtio Venus ICD and explicitly disallow vtest transport. */
    setenv("VK_DRIVER_FILES", "/usr/share/vulkan/icd.d/virtio_icd.x86_64.json", 1);
    unsetenv("VN_DEBUG");

    void *lib = dlopen("libvulkan.so.1", RTLD_NOW | RTLD_LOCAL);
    if (!lib) {
        fprintf(stderr, "sandbox-vm-gpu-probe: dlopen(libvulkan.so.1): %s\n", dlerror());
        return 1;
    }

    PFN_vkGetInstanceProcAddr pGetProc = (PFN_vkGetInstanceProcAddr)dlsym(lib, "vkGetInstanceProcAddr");
    if (!pGetProc) {
        fprintf(stderr, "sandbox-vm-gpu-probe: missing vkGetInstanceProcAddr\n");
        return 1;
    }

#define LOAD_INST(inst, name) PFN_##name p_##name = (PFN_##name)pGetProc(inst, #name); \
    if (!p_##name) { fprintf(stderr, "sandbox-vm-gpu-probe: missing %s\n", #name); return 1; }

    LOAD_INST(NULL, vkCreateInstance);

    VkApplicationInfo app = {
        .sType = VK_STRUCTURE_TYPE_APPLICATION_INFO,
        .pApplicationName = "sandbox-vm-gpu-probe",
        .apiVersion = VK_API_VERSION_1_2,
    };
    VkInstanceCreateInfo ici = {
        .sType = VK_STRUCTURE_TYPE_INSTANCE_CREATE_INFO,
        .pApplicationInfo = &app,
    };
    VkInstance inst = NULL;
    VkResult vr = p_vkCreateInstance(&ici, NULL, &inst);
    if (vr != VK_SUCCESS || !inst) {
        fprintf(stderr, "sandbox-vm-gpu-probe: vkCreateInstance failed: %d\n", vr);
        return 1;
    }

    LOAD_INST(inst, vkDestroyInstance);
    LOAD_INST(inst, vkEnumeratePhysicalDevices);
    LOAD_INST(inst, vkGetPhysicalDeviceProperties2);
    LOAD_INST(inst, vkCreateDevice);
    LOAD_INST(inst, vkDestroyDevice);
    LOAD_INST(inst, vkGetDeviceQueue);
    LOAD_INST(inst, vkCreateCommandPool);
    LOAD_INST(inst, vkDestroyCommandPool);
    LOAD_INST(inst, vkAllocateCommandBuffers);
    LOAD_INST(inst, vkBeginCommandBuffer);
    LOAD_INST(inst, vkEndCommandBuffer);
    LOAD_INST(inst, vkCreateFence);
    LOAD_INST(inst, vkDestroyFence);
    LOAD_INST(inst, vkQueueSubmit);
    LOAD_INST(inst, vkWaitForFences);
    LOAD_INST(inst, vkQueueWaitIdle);

    uint32_t count = 0;
    vr = p_vkEnumeratePhysicalDevices(inst, &count, NULL);
    if (vr != VK_SUCCESS || count == 0) {
        fprintf(stderr, "sandbox-vm-gpu-probe: no Vulkan physical devices (vr=%d, count=%u)\n", vr, count);
        p_vkDestroyInstance(inst, NULL);
        return 1;
    }
    if (count > 8) count = 8;
    VkPhysicalDevice devs[8];
    vr = p_vkEnumeratePhysicalDevices(inst, &count, devs);
    if (vr != VK_SUCCESS) {
        fprintf(stderr, "sandbox-vm-gpu-probe: enumerate devices failed: %d\n", vr);
        p_vkDestroyInstance(inst, NULL);
        return 1;
    }

    VkPhysicalDevice chosen = NULL;
    char chosen_name[256] = {0};
    for (uint32_t i = 0; i < count; i++) {
        VkPhysicalDeviceDriverProperties dprop;
        memset(&dprop, 0, sizeof(dprop));
        dprop.sType = VK_STRUCTURE_TYPE_PHYSICAL_DEVICE_DRIVER_PROPERTIES;

        VkPhysicalDeviceProperties2Padded p2;
        memset(&p2, 0, sizeof(p2));
        p2.sType = VK_STRUCTURE_TYPE_PHYSICAL_DEVICE_PROPERTIES_2;
        p2.pNext = &dprop;

        p_vkGetPhysicalDeviceProperties2(devs[i], &p2);
        if (dprop.driverID == VK_DRIVER_ID_MESA_VENUS) {
            chosen = devs[i];
            snprintf(chosen_name, sizeof(chosen_name), "%s", p2.properties.deviceName);
            break;
        }
    }
    if (!chosen) {
        fprintf(stderr, "sandbox-vm-gpu-probe: no VK_DRIVER_ID_MESA_VENUS device found\n");
        p_vkDestroyInstance(inst, NULL);
        return 1;
    }

    float prio = 1.0f;
    VkDeviceQueueCreateInfo qci = {
        .sType = VK_STRUCTURE_TYPE_DEVICE_QUEUE_CREATE_INFO,
        .queueFamilyIndex = 0,
        .queueCount = 1,
        .pQueuePriorities = &prio,
    };
    VkDeviceCreateInfo dci = {
        .sType = VK_STRUCTURE_TYPE_DEVICE_CREATE_INFO,
        .queueCreateInfoCount = 1,
        .pQueueCreateInfos = &qci,
    };
    VkDevice dev = NULL;
    vr = p_vkCreateDevice(chosen, &dci, NULL, &dev);
    if (vr != VK_SUCCESS || !dev) {
        fprintf(stderr, "sandbox-vm-gpu-probe: vkCreateDevice failed: %d\n", vr);
        p_vkDestroyInstance(inst, NULL);
        return 1;
    }

    VkQueue queue = NULL;
    p_vkGetDeviceQueue(dev, 0, 0, &queue);

    VkCommandPoolCreateInfo cpci = {
        .sType = VK_STRUCTURE_TYPE_COMMAND_POOL_CREATE_INFO,
        .queueFamilyIndex = 0,
    };
    VkCommandPool pool = 0;
    vr = p_vkCreateCommandPool(dev, &cpci, NULL, &pool);
    if (vr != VK_SUCCESS) {
        fprintf(stderr, "sandbox-vm-gpu-probe: vkCreateCommandPool failed: %d\n", vr);
        return 1;
    }

    VkCommandBufferAllocateInfo cbai = {
        .sType = VK_STRUCTURE_TYPE_COMMAND_BUFFER_ALLOCATE_INFO,
        .commandPool = pool,
        .level = VK_COMMAND_BUFFER_LEVEL_PRIMARY,
        .commandBufferCount = 1,
    };
    VkCommandBuffer cmd = NULL;
    vr = p_vkAllocateCommandBuffers(dev, &cbai, &cmd);
    if (vr != VK_SUCCESS) {
        fprintf(stderr, "sandbox-vm-gpu-probe: vkAllocateCommandBuffers failed: %d\n", vr);
        return 1;
    }

    VkCommandBufferBeginInfo cbbi = {
        .sType = VK_STRUCTURE_TYPE_COMMAND_BUFFER_BEGIN_INFO,
        .flags = VK_COMMAND_BUFFER_USAGE_ONE_TIME_SUBMIT_BIT,
    };
    vr = p_vkBeginCommandBuffer(cmd, &cbbi);
    if (vr != VK_SUCCESS) {
        fprintf(stderr, "sandbox-vm-gpu-probe: vkBeginCommandBuffer failed: %d\n", vr);
        return 1;
    }
    vr = p_vkEndCommandBuffer(cmd);
    if (vr != VK_SUCCESS) {
        fprintf(stderr, "sandbox-vm-gpu-probe: vkEndCommandBuffer failed: %d\n", vr);
        return 1;
    }

    VkFenceCreateInfo fci = { .sType = VK_STRUCTURE_TYPE_FENCE_CREATE_INFO };
    VkFence fence = 0;
    vr = p_vkCreateFence(dev, &fci, NULL, &fence);
    if (vr != VK_SUCCESS) {
        fprintf(stderr, "sandbox-vm-gpu-probe: vkCreateFence failed: %d\n", vr);
        return 1;
    }

    VkSubmitInfo si = {
        .sType = VK_STRUCTURE_TYPE_SUBMIT_INFO,
        .commandBufferCount = 1,
        .pCommandBuffers = &cmd,
    };
    vr = p_vkQueueSubmit(queue, 1, &si, fence);
    if (vr != VK_SUCCESS) {
        fprintf(stderr, "sandbox-vm-gpu-probe: vkQueueSubmit failed: %d\n", vr);
        return 1;
    }
    vr = p_vkWaitForFences(dev, 1, &fence, 1, 5000000000ULL);
    if (vr != VK_SUCCESS) {
        fprintf(stderr, "sandbox-vm-gpu-probe: vkWaitForFences failed: %d\n", vr);
        return 1;
    }
    vr = p_vkQueueWaitIdle(queue);
    if (vr != VK_SUCCESS) {
        fprintf(stderr, "sandbox-vm-gpu-probe: vkQueueWaitIdle failed: %d\n", vr);
        return 1;
    }

    /* Sanitize newlines in device name before printing handshake line. */
    for (char *p = chosen_name; *p; p++) {
        if (*p == '\n' || *p == '\r') *p = ' ';
    }
    printf("GPU_READY %s\n", chosen_name);
    fflush(stdout);

    p_vkDestroyFence(dev, fence, NULL);
    p_vkDestroyCommandPool(dev, pool, NULL);
    p_vkDestroyDevice(dev, NULL);
    p_vkDestroyInstance(inst, NULL);
    return 0;
}

/* Virtio-GPU ioctl definitions for capset refusal probe. */
struct drm_virtgpu_get_caps {
    uint32_t cap_set_id;
    uint32_t cap_set_ver;
    uint64_t addr;
    uint32_t size;
    uint32_t pad;
};
struct drm_virtgpu_context_set_param {
    uint64_t param;
    uint64_t value;
};
struct drm_virtgpu_context_init {
    uint32_t num_params;
    uint32_t pad;
    uint64_t ctx_set_params;
};
struct drm_virtgpu_execbuffer {
    uint32_t flags;
    uint32_t size;
    uint64_t command;
    uint64_t bo_handles;
    uint32_t num_bo_handles;
    int32_t fence_fd;
    uint32_t ring_idx;
    uint32_t pad;
};
#define DRM_COMMAND_BASE 0x40
#define DRM_IOCTL_VIRTGPU_EXECBUFFER   _IOWR('d', DRM_COMMAND_BASE + 0x02, struct drm_virtgpu_execbuffer)
#define DRM_IOCTL_VIRTGPU_GET_CAPS     _IOWR('d', DRM_COMMAND_BASE + 0x09, struct drm_virtgpu_get_caps)
#define DRM_IOCTL_VIRTGPU_CONTEXT_INIT _IOWR('d', DRM_COMMAND_BASE + 0x0b, struct drm_virtgpu_context_init)
#define VIRTGPU_CONTEXT_PARAM_CAPSET_ID 0x0001
#define VIRTGPU_CONTEXT_PARAM_NUM_RINGS 0x0002

static int check_context_refusal(void) {
    int fd = open("/dev/dri/renderD128", O_RDWR);
    if (fd < 0) {
        perror("sandbox-vm-gpu-probe: open(/dev/dri/renderD128)");
        return 1;
    }

    /*
     * Verify VirGL (1), VirGL2 (2), and DRM (6) return empty caps (all-zero),
     * while Venus (4) and Cross-Domain (5) return populated caps.
     */
    struct { uint32_t id; const char *name; int expect_empty; } caps[] = {
        {1, "VIRGL", 1},
        {2, "VIRGL2", 1},
        {4, "VENUS", 0},
        {5, "CROSS_DOMAIN", 0},
        {6, "DRM", 1},
    };
    int failed = 0;
    uint8_t buf[1024];
    for (size_t i = 0; i < sizeof(caps)/sizeof(caps[0]); i++) {
        memset(buf, 0, sizeof(buf));
        struct drm_virtgpu_get_caps gc = {
            .cap_set_id = caps[i].id,
            .cap_set_ver = 0,
            .addr = (uint64_t)(uintptr_t)buf,
            .size = sizeof(buf),
        };
        int rc = ioctl(fd, DRM_IOCTL_VIRTGPU_GET_CAPS, &gc);
        int nonzero = 0;
        for (size_t j = 0; j < sizeof(buf); j++) {
            if (buf[j] != 0) { nonzero = 1; break; }
        }
        printf("CAPSET %s id=%u rc=%d nonzero=%d\n", caps[i].name, caps[i].id, rc, nonzero);
        if (caps[i].expect_empty && rc == 0 && nonzero) {
            fprintf(stderr, "sandbox-vm-gpu-probe: UNEXPECTED non-empty caps for %s\n", caps[i].name);
            failed = 1;
        }
        if (!caps[i].expect_empty && (rc != 0 || !nonzero)) {
            fprintf(stderr, "sandbox-vm-gpu-probe: expected populated caps for %s\n", caps[i].name);
            failed = 1;
        }
    }
    close(fd);

    /*
     * Also trigger CONTEXT_INIT + EXECBUFFER for VirGL, VirGL2, and DRM so
     * virtio-gpu submits CTX_CREATE (0x200) to the host (which rejects them
     * with VIRTIO_GPU_RESP_ERR_UNSPEC 0x1200 in kernel dmesg).
     */
    uint32_t forbidden[] = {1, 2, 6};
    for (size_t i = 0; i < sizeof(forbidden)/sizeof(forbidden[0]); i++) {
        int cfd = open("/dev/dri/renderD128", O_RDWR);
        if (cfd < 0) continue;
        struct drm_virtgpu_context_set_param params[2] = {
            { .param = VIRTGPU_CONTEXT_PARAM_CAPSET_ID, .value = forbidden[i] },
            { .param = VIRTGPU_CONTEXT_PARAM_NUM_RINGS, .value = 1 },
        };
        struct drm_virtgpu_context_init ci = {
            .num_params = forbidden[i] == 6 ? 2 : 1,
            .ctx_set_params = (uint64_t)(uintptr_t)params,
        };
        (void)ioctl(cfd, DRM_IOCTL_VIRTGPU_CONTEXT_INIT, &ci);
        uint32_t nop = 0;
        struct drm_virtgpu_execbuffer eb = { .size = 4, .command = (uint64_t)(uintptr_t)&nop };
        (void)ioctl(cfd, DRM_IOCTL_VIRTGPU_EXECBUFFER, &eb);
        usleep(50000);
        close(cfd);
    }
    return failed;
}

int main(int argc, char **argv) {
    if (argc == 2 && strcmp(argv[1], "--check-context-refusal") == 0) {
        return check_context_refusal();
    }
    return probe_venus_submit();
}
