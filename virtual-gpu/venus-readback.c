/* Offscreen Venus test. A fence alone can work even when a host-visible
 * allocation cannot cross the socket. Clear an image to alternating colours
 * and read every pixel back, without a display or a swapchain. */
#include <stdio.h>
#include <stdlib.h>
#include <vulkan/vulkan.h>

#define CHECK(call) do { \
    VkResult result = (call); \
    if (result != VK_SUCCESS) { \
        fprintf(stderr, "%s returned %d\n", #call, result); \
        exit(1); \
    } \
} while (0)

static VkDeviceMemory allocate(VkPhysicalDevice gpu, VkDevice dev,
                               VkMemoryRequirements req, VkMemoryPropertyFlags flags)
{
    VkPhysicalDeviceMemoryProperties props;
    vkGetPhysicalDeviceMemoryProperties(gpu, &props);
    for (unsigned i = 0; i < props.memoryTypeCount; ++i) {
        if (!(req.memoryTypeBits & (1u << i)) ||
            (props.memoryTypes[i].propertyFlags & flags) != flags)
            continue;
#ifdef TIMING
        if (flags & VK_MEMORY_PROPERTY_HOST_VISIBLE_BIT) {
            VkMemoryPropertyFlags actual = props.memoryTypes[i].propertyFlags;
            printf("Readback type %u heap %u flags %#x host-cached=%s device-local=%s\n",
                   i, props.memoryTypes[i].heapIndex, actual,
                   actual & VK_MEMORY_PROPERTY_HOST_CACHED_BIT ? "yes" : "no",
                   actual & VK_MEMORY_PROPERTY_DEVICE_LOCAL_BIT ? "yes" : "no");
        }
#endif
        VkMemoryAllocateInfo info = {
            .sType = VK_STRUCTURE_TYPE_MEMORY_ALLOCATE_INFO,
            .allocationSize = req.size, .memoryTypeIndex = i,
        };
        VkDeviceMemory mem;
        CHECK(vkAllocateMemory(dev, &info, NULL, &mem));
        return mem;
    }
    fprintf(stderr, "No compatible memory type for flags %#x\n", flags);
    exit(1);
}

static void clear_frame(VkDevice dev, VkQueue queue, VkCommandBuffer cmd, VkFence fence,
                        VkImage image, VkExtent3D extent, VkBuffer buffer, int red)
{
    VkCommandBufferBeginInfo begin = {.sType = VK_STRUCTURE_TYPE_COMMAND_BUFFER_BEGIN_INFO};
    CHECK(vkBeginCommandBuffer(cmd, &begin));
    VkImageMemoryBarrier barrier = {
        .sType = VK_STRUCTURE_TYPE_IMAGE_MEMORY_BARRIER,
        .oldLayout = VK_IMAGE_LAYOUT_UNDEFINED, .newLayout = VK_IMAGE_LAYOUT_TRANSFER_DST_OPTIMAL,
        .dstAccessMask = VK_ACCESS_TRANSFER_WRITE_BIT, .image = image,
        .srcQueueFamilyIndex = VK_QUEUE_FAMILY_IGNORED, .dstQueueFamilyIndex = VK_QUEUE_FAMILY_IGNORED,
        .subresourceRange = {VK_IMAGE_ASPECT_COLOR_BIT, 0, 1, 0, 1},
    };
    vkCmdPipelineBarrier(cmd, VK_PIPELINE_STAGE_TOP_OF_PIPE_BIT, VK_PIPELINE_STAGE_TRANSFER_BIT,
                         0, 0, NULL, 0, NULL, 1, &barrier);
    VkClearColorValue colour = {.float32 = {red, 1 - red, 0, 1}};
    vkCmdClearColorImage(cmd, image, barrier.newLayout, &colour, 1, &barrier.subresourceRange);
    if (buffer) {
        barrier.oldLayout = barrier.newLayout;
        barrier.newLayout = VK_IMAGE_LAYOUT_TRANSFER_SRC_OPTIMAL;
        barrier.srcAccessMask = VK_ACCESS_TRANSFER_WRITE_BIT;
        barrier.dstAccessMask = VK_ACCESS_TRANSFER_READ_BIT;
        vkCmdPipelineBarrier(cmd, VK_PIPELINE_STAGE_TRANSFER_BIT, VK_PIPELINE_STAGE_TRANSFER_BIT,
                             0, 0, NULL, 0, NULL, 1, &barrier);
        VkBufferImageCopy copy = {
            .imageSubresource = {VK_IMAGE_ASPECT_COLOR_BIT, 0, 0, 1}, .imageExtent = extent,
        };
        vkCmdCopyImageToBuffer(cmd, image, barrier.newLayout, buffer, 1, &copy);
        VkMemoryBarrier host = {
            .sType = VK_STRUCTURE_TYPE_MEMORY_BARRIER, .srcAccessMask = VK_ACCESS_TRANSFER_WRITE_BIT,
            .dstAccessMask = VK_ACCESS_HOST_READ_BIT,
        };
        vkCmdPipelineBarrier(cmd, VK_PIPELINE_STAGE_TRANSFER_BIT, VK_PIPELINE_STAGE_HOST_BIT,
                             0, 1, &host, 0, NULL, 0, NULL);
    }
    CHECK(vkEndCommandBuffer(cmd));
    VkSubmitInfo submit = {
        .sType = VK_STRUCTURE_TYPE_SUBMIT_INFO, .commandBufferCount = 1, .pCommandBuffers = &cmd,
    };
    CHECK(vkQueueSubmit(queue, 1, &submit, fence));
    CHECK(vkWaitForFences(dev, 1, &fence, VK_TRUE, 5000000000ULL));
    CHECK(vkResetFences(dev, 1, &fence));
}

#ifdef TIMING
#include "venus-timing.h"
int main(int argc, char **argv)
{
    int width, height;
    if (argc != 2 || sscanf(argv[1], "%4dx%4d", &width, &height) != 2 ||
        width < 1 || height < 1 || width > 4096 || height > 4096) return 2;
    int pixels = width * height;
#else
int main(void)
{
    enum { width = 64, height = 64, pixels = width * height, frames = 32 };
#endif
    setbuf(stdout, NULL);
    VkApplicationInfo app = {
        .sType = VK_STRUCTURE_TYPE_APPLICATION_INFO, .apiVersion = VK_API_VERSION_1_2,
    };
    VkInstanceCreateInfo ici = {
        .sType = VK_STRUCTURE_TYPE_INSTANCE_CREATE_INFO, .pApplicationInfo = &app,
    };
    VkInstance instance;
    CHECK(vkCreateInstance(&ici, NULL, &instance));
    VkPhysicalDevice gpu;
    uint32_t count = 1;
    VkResult status = vkEnumeratePhysicalDevices(instance, &count, &gpu);
    if ((status != VK_SUCCESS && status != VK_INCOMPLETE) || !count) {
        fprintf(stderr, "No Vulkan device (result %d)\n", status);
        return 1;
    }
    VkPhysicalDeviceDriverProperties driver = {
        .sType = VK_STRUCTURE_TYPE_PHYSICAL_DEVICE_DRIVER_PROPERTIES,
    };
    VkPhysicalDeviceProperties2 props = {
        .sType = VK_STRUCTURE_TYPE_PHYSICAL_DEVICE_PROPERTIES_2, .pNext = &driver,
    };
    vkGetPhysicalDeviceProperties2(gpu, &props);
    printf("Device: %s\n", props.properties.deviceName);
    if (driver.driverID != VK_DRIVER_ID_MESA_VENUS) {
        fprintf(stderr, "Expected the Mesa Venus driver\n");
        return 1;
    }
    float priority = 1;
    VkDeviceQueueCreateInfo qci = {
        .sType = VK_STRUCTURE_TYPE_DEVICE_QUEUE_CREATE_INFO,
        .queueCount = 1, .pQueuePriorities = &priority,
    };
    VkDeviceCreateInfo dci = {
        .sType = VK_STRUCTURE_TYPE_DEVICE_CREATE_INFO,
        .queueCreateInfoCount = 1, .pQueueCreateInfos = &qci,
    };
    VkDevice dev;
    CHECK(vkCreateDevice(gpu, &dci, NULL, &dev));
    VkQueue queue;
    vkGetDeviceQueue(dev, 0, 0, &queue);

    puts("Allocating host-visible readback buffer");
    VkBufferCreateInfo bci = {
        .sType = VK_STRUCTURE_TYPE_BUFFER_CREATE_INFO,
        .size = pixels * 4, .usage = VK_BUFFER_USAGE_TRANSFER_DST_BIT,
    };
    VkBuffer buffer;
    CHECK(vkCreateBuffer(dev, &bci, NULL, &buffer));
    VkMemoryRequirements req;
    vkGetBufferMemoryRequirements(dev, buffer, &req);
    VkMemoryPropertyFlags flags = VK_MEMORY_PROPERTY_HOST_VISIBLE_BIT |
                                  VK_MEMORY_PROPERTY_HOST_COHERENT_BIT;
#ifdef REQUIRE_CACHED
    flags |= VK_MEMORY_PROPERTY_HOST_CACHED_BIT;
#endif
    VkDeviceMemory dst = allocate(gpu, dev, req, flags);
    CHECK(vkBindBufferMemory(dev, buffer, dst, 0));
    void *mapped;
    puts("Mapping readback buffer");
    CHECK(vkMapMemory(dev, dst, 0, VK_WHOLE_SIZE, 0, &mapped));

    VkImageCreateInfo image_info = {
        .sType = VK_STRUCTURE_TYPE_IMAGE_CREATE_INFO,
        .imageType = VK_IMAGE_TYPE_2D, .format = VK_FORMAT_R8G8B8A8_UNORM,
        .extent = {width, height, 1}, .mipLevels = 1, .arrayLayers = 1,
        .samples = VK_SAMPLE_COUNT_1_BIT, .tiling = VK_IMAGE_TILING_OPTIMAL,
        .usage = VK_IMAGE_USAGE_TRANSFER_SRC_BIT | VK_IMAGE_USAGE_TRANSFER_DST_BIT,
    };
    VkImage image;
    CHECK(vkCreateImage(dev, &image_info, NULL, &image));
    vkGetImageMemoryRequirements(dev, image, &req);
    VkDeviceMemory src = allocate(gpu, dev, req, VK_MEMORY_PROPERTY_DEVICE_LOCAL_BIT);
    CHECK(vkBindImageMemory(dev, image, src, 0));
    VkCommandPoolCreateInfo pci = {
        .sType = VK_STRUCTURE_TYPE_COMMAND_POOL_CREATE_INFO,
        .flags = VK_COMMAND_POOL_CREATE_RESET_COMMAND_BUFFER_BIT,
    };
    VkCommandPool pool;
    CHECK(vkCreateCommandPool(dev, &pci, NULL, &pool));
    VkCommandBufferAllocateInfo cai = {
        .sType = VK_STRUCTURE_TYPE_COMMAND_BUFFER_ALLOCATE_INFO,
        .commandPool = pool, .commandBufferCount = 1,
    };
    VkCommandBuffer cmd;
    CHECK(vkAllocateCommandBuffers(dev, &cai, &cmd));
    VkFenceCreateInfo fci = {.sType = VK_STRUCTURE_TYPE_FENCE_CREATE_INFO};
    VkFence fence;
    CHECK(vkCreateFence(dev, &fci, NULL, &fence));
#ifdef TIMING
    for (int pass = 0; pass < 2; ++pass) {
        double start = 0;
        int frame = -4;
        do {
            if (!frame) start = now();
            clear_frame(dev, queue, cmd, fence, image, image_info.extent,
                        pass ? buffer : VK_NULL_HANDLE, frame & 1);
            ++frame;
        } while (frame < 10 || now() - start < .75);
        report(pass ? "clear + readback" : "offscreen clear", pixels * 4, frame, start);
        if (!pass) continue;
        int red = (frame - 1) & 1;
#else
    for (int frame = 0; frame < frames; ++frame) {
        int red = frame & 1;
        clear_frame(dev, queue, cmd, fence, image, image_info.extent, buffer, red);
#endif
        const unsigned char *p = mapped;
        for (int i = 0; i < pixels; ++i, p += 4) {
            if (p[0] != red * 255 || p[1] != (1 - red) * 255 || p[2] || p[3] != 255) {
                fprintf(stderr, "Frame %d pixel %d returned %u %u %u %u\n",
                        frame, i, p[0], p[1], p[2], p[3]);
                return 1;
            }
        }
    }
#ifdef TIMING
    transfers(mapped, width, height);
#else
    printf("Verified %d frames of %d pixels\n", frames, pixels);
#endif
    vkDestroyFence(dev, fence, NULL);
    vkDestroyCommandPool(dev, pool, NULL);
    vkDestroyImage(dev, image, NULL);
    vkFreeMemory(dev, src, NULL);
    vkUnmapMemory(dev, dst);
    vkDestroyBuffer(dev, buffer, NULL);
    vkFreeMemory(dev, dst, NULL);
    vkDestroyDevice(dev, NULL);
    vkDestroyInstance(instance, NULL);
    return 0;
}
