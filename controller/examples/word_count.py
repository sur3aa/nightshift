"""
Example job: count words per line.

Run it split across all nodes:
    python controller.py run-script examples/word_count.py --input examples/lines.txt --split

Every task gets:
    INPUT_FILE  -> its own chunk of lines.txt
    OUTPUT_DIR  -> folder whose files are sent back to the controller PC
results/<job>/merged/word_counts.json is ONE list with the rows of all chunks.
"""
import json
import os

inp = os.environ["INPUT_FILE"]
out_dir = os.environ["OUTPUT_DIR"]
chunk = os.environ.get("CHUNK_INDEX", "0")
node = os.environ.get("NODE_NAME", "?")

rows = []
with open(inp, encoding="utf-8") as f:
    for line in f:
        line = line.strip()
        if line:
            rows.append({"text": line, "words": len(line.split()), "chunk": int(chunk), "node": node})

with open(os.path.join(out_dir, "word_counts.json"), "w", encoding="utf-8") as f:
    json.dump(rows, f, ensure_ascii=False, indent=1)

print(f"chunk {chunk} on {node}: {len(rows)} lines")
