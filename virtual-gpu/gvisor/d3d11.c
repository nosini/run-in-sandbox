// A 64-bit Windows client for the gVisor Venus probe.
#define COBJMACROS
#define INITGUID
#include <windows.h>
#include <d3d11.h>
#include <d3dcompiler.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

static void check(HRESULT hr, const char *what)
{
    if (hr != S_OK) {
        fprintf(stderr, "%s failed (0x%08lx)\n", what, hr);
        exit(1);
    }
}

// One full-screen triangle. The disk travels across the X11 sample strip.
static ID3DBlob *compile(const char *entry, const char *profile)
{
    static const char source[] =
        "cbuffer Frame { float2 center; };"
        "float4 vertex(uint i : SV_VertexID) : SV_Position {"
        "  return float4(i == 2 ? 3 : -1, i == 1 ? 3 : -1, 0, 1);"
        "}"
        "float4 pixel(float4 p : SV_Position) : SV_Target {"
        "  float d = length(p.xy - center);"
        "  return lerp(float4(0.04,0.09,0.17,1), float4(0.125,0.875,0.75,1), saturate(76-d));"
        "}";
    ID3DBlob *code = NULL, *errors = NULL;
    HRESULT hr = D3DCompile(source, strlen(source), NULL, NULL, NULL, entry, profile,
                            0, 0, &code, &errors);
    if (errors) {
        fwrite(ID3D10Blob_GetBufferPointer(errors), 1, ID3D10Blob_GetBufferSize(errors), stderr);
        ID3D10Blob_Release(errors);
    }
    check(hr, entry);
    return code;
}

int main(void)
{
    HWND window = CreateWindowA("STATIC", "Direct3D 11", WS_POPUP | WS_VISIBLE,
                                0, 0, 800, 600, NULL, NULL, NULL, NULL);
    if (!window) {
        fprintf(stderr, "CreateWindow failed (%lu)\n", GetLastError());
        return 1;
    }
    DXGI_SWAP_CHAIN_DESC desc = {
        .BufferDesc = {.Width = 800, .Height = 600, .Format = DXGI_FORMAT_R8G8B8A8_UNORM},
        .SampleDesc = {1, 0}, .BufferUsage = DXGI_USAGE_RENDER_TARGET_OUTPUT,
        .BufferCount = 2, .OutputWindow = window, .Windowed = TRUE,
    };
    ID3D11Device *device;
    ID3D11DeviceContext *ctx;
    IDXGISwapChain *swap;
    check(D3D11CreateDeviceAndSwapChain(NULL, D3D_DRIVER_TYPE_HARDWARE, NULL, 0, NULL, 0,
                                       D3D11_SDK_VERSION, &desc, &swap, &device, NULL, &ctx),
          "D3D11CreateDeviceAndSwapChain");
    ID3D11Texture2D *buffer;
    ID3D11RenderTargetView *target;
    check(IDXGISwapChain_GetBuffer(swap, 0, &IID_ID3D11Texture2D, (void **)&buffer), "GetBuffer");
    check(ID3D11Device_CreateRenderTargetView(device, (ID3D11Resource *)buffer, NULL, &target),
          "CreateRenderTargetView");
    ID3D11Texture2D_Release(buffer);
    ID3D11DeviceContext_OMSetRenderTargets(ctx, 1, &target, NULL);
    D3D11_VIEWPORT viewport = {0, 0, 800, 600, 0, 1};
    ID3D11DeviceContext_RSSetViewports(ctx, 1, &viewport);
    ID3D11DeviceContext_IASetPrimitiveTopology(ctx, D3D11_PRIMITIVE_TOPOLOGY_TRIANGLELIST);
    ID3D11VertexShader *vs;
    ID3D11PixelShader *ps;
    ID3DBlob *v = compile("vertex", "vs_5_0"), *p = compile("pixel", "ps_5_0");
    check(ID3D11Device_CreateVertexShader(device, ID3D10Blob_GetBufferPointer(v),
          ID3D10Blob_GetBufferSize(v), NULL, &vs), "CreateVertexShader");
    check(ID3D11Device_CreatePixelShader(device, ID3D10Blob_GetBufferPointer(p),
          ID3D10Blob_GetBufferSize(p), NULL, &ps), "CreatePixelShader");
    ID3D10Blob_Release(v);
    ID3D10Blob_Release(p);
    ID3D11DeviceContext_VSSetShader(ctx, vs, NULL, 0);
    ID3D11DeviceContext_PSSetShader(ctx, ps, NULL, 0);
    D3D11_BUFFER_DESC params = {.ByteWidth = 16, .BindFlags = D3D11_BIND_CONSTANT_BUFFER};
    ID3D11Buffer *frame;
    check(ID3D11Device_CreateBuffer(device, &params, NULL, &frame), "CreateBuffer");
    ID3D11DeviceContext_PSSetConstantBuffers(ctx, 0, 1, &frame);
    for (int i = 0; i < 240; i++) {
        MSG msg;
        while (PeekMessage(&msg, NULL, 0, 0, PM_REMOVE)) {
            TranslateMessage(&msg);
            DispatchMessage(&msg);
        }
        float center[4] = {400 + 5 * (abs(i % 120 - 60) - 30), 300, 0, 0};
        ID3D11DeviceContext_UpdateSubresource(ctx, (ID3D11Resource *)frame, 0, NULL, center, 0, 0);
        ID3D11DeviceContext_Draw(ctx, 3, 0);
        check(IDXGISwapChain_Present(swap, 1, 0), "Present");
    }
    ID3D11DeviceContext_ClearState(ctx);
    ID3D11Buffer_Release(frame);
    ID3D11VertexShader_Release(vs);
    ID3D11PixelShader_Release(ps);
    ID3D11RenderTargetView_Release(target);
    IDXGISwapChain_Release(swap);
    ID3D11DeviceContext_Release(ctx);
    ID3D11Device_Release(device);
    DestroyWindow(window);
    puts("D3D11 presented 240 frames");
    return 0;
}
