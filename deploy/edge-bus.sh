#!/bin/sh
# Prints the CAN channel for a simulated site container: a private vcan0 if the kernel has the module,
# otherwise python-can's UDP multicast bus (Docker Desktop has no CAN support).
if ip link show vcan0 >/dev/null 2>&1 ||
   { ip link add vcan0 type vcan && ip link set vcan0 up; } 2>/dev/null; then
  echo vcan0
else
  echo "no vcan in this kernel: using UDP multicast instead of SocketCAN" >&2
  echo "udp:239.74.163.${CW_BUS_NUMBER:-2}"
fi
