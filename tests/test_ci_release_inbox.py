import hashlib
import io
import os
import tempfile
import unittest
from pathlib import Path

from ops.ru.ci_release_inbox import LIMIT, parse, receive, stage


class ReleaseIntakeTests(unittest.TestCase):
    data = b"synthetic release fixture"
    digest = hashlib.sha256(data).hexdigest()

    def command(self):
        return f"stage bot {'a' * 40} {self.digest} {len(self.data)}"

    def test_only_fixed_operations_and_bounded_sizes(self):
        self.assertEqual(parse(self.command()), ("bot", "a" * 40, self.digest, len(self.data)))
        for invalid in ("id", "rsync --server", self.command() + " extra",
                        self.command().replace(" bot ", " ../bot "),
                        f"stage bot {'a' * 40} {self.digest} {LIMIT + 1}"):
            with self.assertRaises(ValueError):
                parse(invalid)

    def test_rejects_bad_hash_size_and_trailing_bytes(self):
        for data, digest, size in ((self.data, "0" * 64, len(self.data)),
                                   (self.data[:-1], self.digest, len(self.data)),
                                   (self.data + b"\0", self.digest, len(self.data))):
            with self.assertRaises(ValueError):
                receive(io.BytesIO(data), io.BytesIO(), digest, size)

    @unittest.skipUnless(os.name == "posix", "uses Linux advisory locking")
    def test_preserves_an_existing_slot_and_exposes_only_opaque_bytes(self):
        with tempfile.TemporaryDirectory() as work:
            inbox = Path(work).resolve()
            receipt = stage(self.command(), io.BytesIO(self.data), inbox)
            self.assertEqual(receipt["sha256"], self.digest)
            with self.assertRaises(ValueError):
                stage(self.command(), io.BytesIO(self.data), inbox)
            self.assertEqual((inbox / "bot" / "release.tar.gz").read_bytes(), self.data)
