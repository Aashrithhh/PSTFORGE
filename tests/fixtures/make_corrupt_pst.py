"""Regenerate the corrupt/truncated PST fixtures (synthetic by construction)."""
import random
from pathlib import Path

HERE = Path(__file__).parent

# A file with the PST magic (!BDN) but garbage structure.
random_bytes = random.Random(1234).randbytes(64 * 1024)
(HERE / "corrupt.pst").write_bytes(b"!BDN" + random_bytes)

# A file too short to contain a valid PST header/index.
(HERE / "truncated.pst").write_bytes(b"!BDN" + b"\x00" * 512)

print("fixtures written")
