#!/usr/bin/env bash
# Example shell job:  python controller.py run-script examples/hello.sh --broadcast
echo "Hello from $NODE_NAME ($(nproc) CPUs, $(free -m | awk '/Mem:/{print $7}') MB free)"
python3 - <<'PY' > "$OUTPUT_DIR/node.json"
import json, os, platform
print(json.dumps({"node": os.environ["NODE_NAME"], "kernel": platform.release(), "cpus": os.cpu_count()}))
PY
