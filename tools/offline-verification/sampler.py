"""Sample S5's model transfer cheaply, at a fixed interval, until stopped.

usage: python3 sampler.py PACKETS MODELS_DIR OUT [INTERVAL_SECONDS]

Each sample is one tab-separated line in OUT:

    t  model_bytes  app_packets  app_in  app_out  app_in_bytes  last_app_packet

- t: when the sample was taken (epoch seconds, the clock tcpdump -tt uses);
- model_bytes: the size of every file under MODELS_DIR (the profile's model
  folder, where the packaged app writes the download, partial file included);
- app_packets / app_in / app_out / app_in_bytes: packets the capture
  attributed to a BabelFishR process (proc or eproc) since the sampler
  started, all / incoming / outgoing, and the payload ("length N") of the
  incoming ones;
- last_app_packet: the capture's timestamp of the latest such packet.

Only what the capture appended since the previous sample is read (from the
end of the file at start), so a sample stays cheap however large the
capture grows. Nothing here touches the network.
"""

from __future__ import annotations

import os
import re
import sys
import time

PACKETS, MODELS, OUT = sys.argv[1:4]
INTERVAL = float(sys.argv[4]) if len(sys.argv) > 4 else 0.5
APP = re.compile(r"proc BabelFishR:\d+")
LENGTH = re.compile(r"\blength (\d+)")


def model_bytes() -> int:
    total = 0
    for root, _, files in os.walk(MODELS):
        for name in files:
            try:
                total += os.lstat(os.path.join(root, name)).st_size
            except OSError:
                pass
    return total


def main() -> None:
    try:
        offset = os.path.getsize(PACKETS)
    except OSError:
        offset = 0
    rest = b""
    packets = incoming = outgoing = in_bytes = 0
    last = ""
    with open(OUT, "a", encoding="utf-8") as out:
        out.write("t\tmodel_bytes\tapp_packets\tapp_in\tapp_out\tapp_in_bytes\tlast_app_packet\n")
        while True:
            try:
                with open(PACKETS, "rb") as capture:
                    capture.seek(offset)
                    data = capture.read()
            except OSError:
                data = b""
            offset += len(data)
            data = rest + data
            cut = data.rfind(b"\n") + 1
            rest = data[cut:]
            for raw in data[:cut].split(b"\n"):
                if b"BabelFishR:" not in raw:
                    continue
                line = raw.decode("utf-8", "replace")
                if not APP.search(line):
                    continue
                packets += 1
                head = line.split(")", 1)[0]
                if ", in," in head:
                    incoming += 1
                    found = LENGTH.search(line)
                    in_bytes += int(found.group(1)) if found else 0
                elif ", out," in head:
                    outgoing += 1
                last = line.split(" ", 1)[0]
            out.write(f"{time.time():.3f}\t{model_bytes()}\t{packets}\t{incoming}\t"
                      f"{outgoing}\t{in_bytes}\t{last}\n")
            out.flush()
            time.sleep(INTERVAL)


if __name__ == "__main__":
    main()
