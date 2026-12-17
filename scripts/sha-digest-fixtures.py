#!/usr/bin/env python3
"""Print the digests sha-digest expects after a number of rounds.

The reference is Python's hashlib and hmac, not the Haskell library under
test, so a library or compiler bug cannot agree with itself. Paste the output
into ``expectedDigests`` in ``benchmarks/sha-digest/Main.hs``.
"""

import argparse
import hashlib
import hmac

MASK = (1 << 64) - 1


def chunk() -> bytes:
    """The 4 KiB of the benchmark's linear congruential generator, seed 42."""
    seed = 42
    out = bytearray()
    for _ in range(4096):
        out.append((seed >> 33) & 0xFF)
        seed = (seed * 6364136223846793005 + 1442695040888963407) & MASK
    return bytes(out)


def digests(rounds: int) -> list:
    """The four chains of ``Main.hs`` after ``rounds`` rounds, in hex."""
    block = chunk()
    sha256, sha512 = b"", b""
    mac256, mac512 = block[:32], block[:64]
    for _ in range(rounds):
        sha256 = hashlib.sha256(block + sha256).digest()
        sha512 = hashlib.sha512(block + sha512).digest()
        mac256 = hmac.new(mac256, block, hashlib.sha256).digest()
        mac512 = hmac.new(mac512, block, hashlib.sha512).digest()
    return [value.hex() for value in (sha256, sha512, mac256, mac512)]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("rounds", nargs="+", type=int)
    args = parser.parse_args()
    entries = []
    for rounds in sorted(set(args.rounds)):
        lines = ",\n".join(f'        "{value}"' for value in digests(rounds))
        entries.append(f"( {rounds},\n      [\n{lines}\n      ]\n    )")
    print("  [ " + ",\n    ".join(entries) + "\n  ]")


if __name__ == "__main__":
    main()
