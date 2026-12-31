import os
import unittest

try:
    import tgcrypto
except ImportError:
    tgcrypto = None


@unittest.skipIf(tgcrypto is None, "Compiled TgCrypto C extension not installed in this environment")
class TestTgCrypto(unittest.TestCase):
    def test_ige256_roundtrip(self):
        key = os.urandom(32)
        iv = os.urandom(32)
        plaintext = b"StreamVault MTProto Accelerated Chunk Test 12345" * 10
        pad_len = 16 - (len(plaintext) % 16)
        plaintext += b"\0" * pad_len

        encrypted = tgcrypto.ige256_encrypt(plaintext, key, iv)
        self.assertNotEqual(plaintext, encrypted)

        decrypted = tgcrypto.ige256_decrypt(encrypted, key, iv)
        self.assertEqual(plaintext, decrypted)

    def test_ctr256_roundtrip(self):
        key = os.urandom(32)
        iv = bytearray(os.urandom(16))
        state = bytearray(1)
        plaintext = b"StreamVault CTR mode verification string" * 5

        encrypted = tgcrypto.ctr256_encrypt(plaintext, key, bytearray(iv), bytearray(state))
        self.assertNotEqual(plaintext, encrypted)

        decrypted = tgcrypto.ctr256_decrypt(encrypted, key, bytearray(iv), bytearray(state))
        self.assertEqual(plaintext, decrypted)

    def test_ctr256_chunked_matches_single_pass(self):
        key = os.urandom(32)
        base_iv = os.urandom(16)
        chunk1 = b"A" * 16
        chunk2 = b"B" * 16

        iv_chunked = bytearray(base_iv)
        st_chunked = bytearray(1)
        enc1 = tgcrypto.ctr256_encrypt(chunk1, key, iv_chunked, st_chunked)
        enc2 = tgcrypto.ctr256_encrypt(chunk2, key, iv_chunked, st_chunked)

        enc_full = tgcrypto.ctr256_encrypt(chunk1 + chunk2, key, bytearray(base_iv), bytearray(1))
        self.assertEqual(enc1 + enc2, enc_full)


if __name__ == "__main__":
    unittest.main()
