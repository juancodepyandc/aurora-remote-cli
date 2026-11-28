import unittest
import tempfile
import hashlib
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import httpx
import pytest
from aurora_cli.transfers import _digest, receive_file

class TestAuroraTransfers(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.workspace = Path(self.temp_dir.name)

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_digest(self):
        test_file = self.workspace / "test.txt"
        test_content = b"Hello Aurora Architecture Master!"
        test_file.write_bytes(test_content)
        expected_hash = hashlib.sha256(test_content).hexdigest()
        self.assertEqual(_digest(test_file), expected_hash)

    def test_reject_path_traversal(self):
        evil_events = [
            {"filename": "../evil.sh"},
            {"filename": "/etc/passwd"},
            {"filename": "subdir/../../secret.txt"},
            {"filename": "c:\\windows\\system32"},
            {"filename": "evil\x00file.txt"},
        ]
        for ev in evil_events:
            with self.subTest(filename=ev["filename"]):
                with self.assertRaises(ValueError):
                    receive_file(ev, client=None, workspace=self.workspace)

    def test_receive_inline_base64_file(self):
        content = b"Inline file content for test"
        import base64
        b64_content = base64.b64encode(content).decode("utf-8")
        event = {
            "filename": "output/test.txt",
            "data": b64_content,
            "size": len(content),
            "sha256": hashlib.sha256(content).hexdigest(),
        }
        target = receive_file(event, client=None, workspace=self.workspace)
        self.assertTrue(target.is_file())
        self.assertEqual(target.read_bytes(), content)

    def test_concurrent_receivers_reuse_verified_bytes(self):
        import base64

        content = b"reusable delivery"
        event = {
            "filename": "output/shared.txt",
            "data": base64.b64encode(content).decode("ascii"),
            "size": len(content),
            "sha256": hashlib.sha256(content).hexdigest(),
        }
        with ThreadPoolExecutor(max_workers=4) as workers:
            received = list(workers.map(lambda _: receive_file(event, None, self.workspace), range(8)))
        assert len(set(received)) == 1
        assert received[0].read_bytes() == content


def test_interrupted_remote_transfer_resumes_and_verifies_the_complete_file(tmp_path, monkeypatch):
    from aurora_cli import transfers

    first_chunk = b'a' * (1024 * 1024)
    remainder = b'end'
    content = first_chunk + remainder
    digest = hashlib.sha256(content).hexdigest()
    received_ranges = []

    class InterruptedStream(httpx.SyncByteStream):
        def __iter__(self):
            yield first_chunk
            raise httpx.ReadError('interrupted')

    def respond(request):
        received_ranges.append(request.headers.get('Range'))
        if len(received_ranges) == 1:
            return httpx.Response(200, stream=InterruptedStream())
        assert request.headers['If-Range'] == f'"{digest}"'
        return httpx.Response(206, headers={
            'Content-Range': f'bytes {len(first_chunk)}-{len(content) - 1}/{len(content)}',
        }, content=remainder)

    monkeypatch.setattr(transfers.time, 'sleep', lambda _: None)
    target = tmp_path / 'delivery.bin'
    target.write_bytes(b'previous verified delivery')
    with httpx.Client(base_url='https://bridge.test', transport=httpx.MockTransport(respond)) as client:
        result = receive_file({
            'filename': target.name, 'url': '/api/cli/artifacts/' + 'a' * 32,
            'sha256': digest, 'size': len(content),
        }, SimpleNamespace(_client=client), tmp_path)
    assert received_ranges == [None, f'bytes={len(first_chunk)}-']
    assert result.read_bytes() == content


def test_transfer_confinement_does_not_resolve_a_destination_being_replaced(tmp_path, monkeypatch):
    import base64

    root = tmp_path.resolve()
    target = root / 'output' / 'proof.txt'
    resolve = Path.resolve

    def resolve_during_rename(path, *args, **kwargs):
        if path == target:
            pytest.fail('The destination file is unstable during publication on Windows')
        return resolve(path, *args, **kwargs)

    monkeypatch.setattr(Path, 'resolve', resolve_during_rename)
    data = b'proof'
    event = {'filename': 'output/proof.txt', 'data': base64.b64encode(data).decode('ascii'),
             'size': len(data), 'sha256': hashlib.sha256(data).hexdigest()}
    assert receive_file(event, None, root).read_bytes() == data

if __name__ == "__main__":
    unittest.main()
