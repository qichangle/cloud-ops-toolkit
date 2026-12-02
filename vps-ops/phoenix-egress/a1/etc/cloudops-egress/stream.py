#!/usr/bin/python3
"""Carry one dedicated Linux point-to-point interface on a restricted SSH channel."""
import fcntl
import os
import signal
import struct
import subprocess
import sys
import threading

def main():
    tun = os.open("/dev/net/tun", os.O_RDWR)
    fcntl.ioctl(tun, 0x400454CA, struct.pack("16sH", b"tun77", 0x1001))
    child = None
    if len(sys.argv) > 1:
        child = subprocess.Popen(sys.argv[1:], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
        source, sink = child.stdout, child.stdin
    else:
        source, sink = sys.stdin.buffer, sys.stdout.buffer

    def transmit():
        try:
            while True:
                packet = os.read(tun, 65535)
                if not packet or packet[0] >> 4 != 4:
                    continue
                sink.write(struct.pack("!H", len(packet)) + packet)
                sink.flush()
        except (BrokenPipeError, OSError):
            os.kill(os.getpid(), signal.SIGTERM)

    threading.Thread(target=transmit, daemon=True).start()
    try:
        while True:
            size = source.read(2)
            if not size:
                break
            if len(size) != 2:
                raise ValueError("incomplete tunnel header")
            length, = struct.unpack("!H", size)
            packet = source.read(length)
            if len(packet) != length or length < 20 or packet[0] >> 4 != 4:
                raise ValueError("invalid IPv4 frame")
            os.write(tun, packet)
    finally:
        if child is not None:
            child.terminate()
            child.wait(timeout=5)

if __name__ == "__main__":
    main()
