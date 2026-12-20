CC ?= gcc
CFLAGS ?= -O2 -Wall -Wextra -Werror
INIT_CFLAGS ?= -Os -ffreestanding -fno-builtin -nostdlib -static -fno-stack-protector -Wall -Wextra -Werror

.PHONY: all guest vmm clean

all: guest vmm

guest: sandbox-vm-init sandbox-vm-gpu-probe

vmm: sandbox-vm

sandbox-vm: sandbox-vm.c
	$(CC) $(CFLAGS) -o $@ $< -lkrun

sandbox-vm-init: sandbox-vm-init.c
	$(CC) $(INIT_CFLAGS) -o $@ $<

sandbox-vm-gpu-probe: sandbox-vm-gpu-probe.c
	$(CC) $(CFLAGS) -o $@ $< -ldl

clean:
	rm -f sandbox-vm sandbox-vm-init sandbox-vm-gpu-probe
