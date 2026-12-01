"""Offline checks for the TOS side of skill media: signing, keys and fetch safety."""
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import sync_assets

# Official TOS documentation test vector, shared with tests/tos-sign.test.mjs so the
# Python and JavaScript signers cannot drift apart unnoticed.
VECTOR_URL = (
    'https://examplebucket.tos-cn-beijing.volces.com/exampleobject'
    '?X-Tos-Algorithm=TOS4-HMAC-SHA256'
    '&X-Tos-Credential=testAK%2F20220101%2Fcn-beijing%2Ftos%2Frequest'
    '&X-Tos-Date=20220101T000000Z'
    '&X-Tos-Expires=86400'
    '&X-Tos-SignedHeaders=host'
    '&X-Tos-Signature=353aa55583eceb222aad4bdcb70d4045a202a4af9a3096f25a656b82c8ec2f56'
)


class SigningTests(unittest.TestCase):
    def test_presign_reproduces_the_official_tos_test_vector(self):
        url = sync_assets.presign_get_url(
            'testAK', 'testSK', 'examplebucket', 'exampleobject', expires=86400,
            now=datetime(2022, 1, 1, tzinfo=timezone.utc))
        self.assertEqual(url, VECTOR_URL)

    def test_canonical_uri_percent_encodes_non_ascii_and_separators(self):
        uri = sync_assets.canonical_uri('ai-for-ads/assets/abc/主播定妆照 2.png')
        self.assertTrue(uri.startswith('/ai-for-ads/assets/abc/'))
        self.assertNotIn(' ', uri)
        self.assertIn('%E4%B8%BB', uri)

    def test_character_set_matches_encodeURIComponent(self):
        # !'()* are escaped by the JavaScript signer; quoting must agree.
        self.assertEqual(sync_assets.rfc3986("a!b'c(d)e*f"), 'a%21b%27c%28d%29e%2Af')
        self.assertEqual(sync_assets.rfc3986('a-b_c.d~e'), 'a-b_c.d~e')


class LabelTests(unittest.TestCase):
    def test_every_declared_asset_kind_maps_to_a_stable_media_name(self):
        cases = {
            'Z001-C001-look-image': 'host',
            'Z001-C002-lineart-image': 'host',
            'Z001-C002-original-image': 'host',
            'Z001-voice-audio': 'voice',
            'P002-room-image': 'room',
        }
        for asset_id, expected in cases.items():
            with self.subTest(asset_id=asset_id):
                self.assertEqual(sync_assets.label_of(asset_id), expected)

    def test_unknown_suffix_is_rejected_instead_of_guessing(self):
        with self.assertRaises(sync_assets.SyncError):
            sync_assets.label_of('Z001-C002-poster')


class ManifestTests(unittest.TestCase):
    def test_every_local_asset_matches_its_declared_content(self):
        """Manifest entries must stay resolvable and self-consistent.

        The key's basename is not part of the contract: objects uploaded before the
        label convention existed keep names like ``03.png``. Only the
        content-addressed prefix and the media extension are guaranteed.
        """
        for asset in sync_assets.load_assets():
            with self.subTest(asset=asset['asset_id']):
                self.assertRegex(asset['sha256'], r'^[0-9a-f]{64}$')
                self.assertGreater(asset['bytes'], 0)
                key = asset.get('tos_key') or ''
                self.assertTrue(key.startswith(f"ai-for-ads/assets/{asset['sha256']}/"), key)
                self.assertRegex(key, r'\.(png|jpg|jpeg|webp|wav|mp3)$')
                self.assertEqual(Path(key).suffix.lower(), Path(asset['file']).suffix.lower())


if __name__ == '__main__':
    unittest.main()
