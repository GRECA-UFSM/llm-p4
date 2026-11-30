#!/bin/bash
# setup_deps.sh — Install all Python dependencies for the LLM-P4 project.
# Run once after BMv2 recompilation or VM reboot.
# Usage: sudo bash setup_deps.sh

set -e

echo "=== Installing Python dependencies ==="
pip3 install "protobuf==3.20.3" --break-system-packages --force-reinstall --no-deps
pip3 install "googleapis-common-protos==1.63.0" --break-system-packages --force-reinstall --no-deps
pip3 install grpcio psutil scapy requests --break-system-packages --no-deps

echo "=== Installing Mininet Python module ==="
cd /home/p4/src/mininet && pip3 install -e . --break-system-packages --no-deps

echo "=== Verifying ==="
python3 -c "
import google.protobuf; print('  protobuf', google.protobuf.__version__)
import google.rpc; print('  google.rpc OK')
import grpc; print('  grpc OK')
from mininet.cli import CLI; print('  mininet OK')
import scapy; print('  scapy OK')
import psutil; print('  psutil OK')
import requests; print('  requests OK')
"

echo "=== All dependencies OK ==="
