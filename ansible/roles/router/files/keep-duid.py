"""Give dhcpcd the DHCP identity dhclient had on the uplink (stdin to
python3, the router role). usage: python3 - DHCLIENT_LEASES DHCPCD_DUID

A router made before Debian 13 got its address with dhclient. The home
router knows it by its DUID; under another one it would hand out another
address, and ports the owner forwarded by hand would lead nowhere. Both
clients build the same client id from the DUID and the card's MAC address.
Prints "kept" when it wrote the DUID, nothing when there is none to keep or
dhcpcd has one already.
"""

import re
import sys
from pathlib import Path

leases, target = Path(sys.argv[1]), Path(sys.argv[2])
# As dhclient writes it: printable characters as they are, the rest as \ooo.
line = re.compile(rb'^default-duid "((?:\\[0-7]{3}|\\.|[^"\\])*)";', re.M)
octal = re.compile(rb"\\([0-7]{3}|.)", re.S)
if target.exists() or not leases.exists():
    sys.exit()
found = line.findall(leases.read_bytes())
if found:
    duid = octal.sub(lambda m: bytes([int(m[1], 8)]) if len(m[1]) == 3 else m[1], found[-1])
    target.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    target.write_text(duid.hex(":") + "\n")
    print("kept")
