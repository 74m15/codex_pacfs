import asyncio
from base64 import urlsafe_b64decode
import json
from types import SimpleNamespace
import unittest
from urllib.parse import parse_qs, urlsplit

from pacfs.drive import DriveError, OneDrive
from pacfs.drive._http import Response
from pacfs.rpc.copy import Copies, CopyConcurrency
from pacfs.rpc.copy_uploads import CopyCommitUncertain, OneDriveCopyUploads


class BatchTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.payload = bytes(range(256)) * 256
        self.posts = []
        self.direct = []
        self.delays = []
        self.sub_status = {}
        self.envelope_status = 200
        self.client = OneDrive(lambda _: "test", transport=self.transport)
        self.uploads = OneDriveCopyUploads(self.client, self)

    def pause_provider(self, provider, delay):
        self.assertEqual(provider, "microsoft")
        self.delays.append(delay)

    @staticmethod
    def response(data, status):
        return Response(status, json.dumps(data).encode())

    async def transport(self, method, url, headers, body):
        self.assertEqual(headers["Authorization"], "Bearer test")
        if method == "POST":
            self.assertTrue(url.endswith("/v1.0/$batch"))
            batch = json.loads(body)["requests"]
            self.posts.append(batch)
            if self.envelope_status != 200:
                return self.response({}, self.envelope_status)
            responses = []
            for entry in batch:
                self.assertEqual(entry["method"], "PUT")
                path = urlsplit(entry["url"])
                self.assertTrue(path.path.startswith("/me/drive/"))
                self.assertEqual(parse_qs(path.query)["@microsoft.graph.conflictBehavior"], ["fail"])
                self.assertEqual(entry["headers"]["Content-Type"], "application/octet-stream")
                data = urlsafe_b64decode(entry["body"])
                self.assertEqual(data, self.payload)
                status = self.sub_status.get(entry["id"], 201)
                item = {"id": entry["id"], "name": path.path.split(":/")[1].rstrip(":"), "size": len(data)}
                responses.append({"id": entry["id"], "status": status, "body": item,
                                  "headers": {"Retry-After": "9"}})
            return self.response({"responses": responses[::-1]}, 200)
        self.assertEqual(method, "PUT")
        self.direct.append(body)
        return self.response({"id": "direct", "name": "file.bin", "size": len(body)}, 201)

    async def run_files(self, count):
        return await asyncio.gather(*(
            self.uploads.upload(f"/v1.0/me/drive/items/folder:/file-{index}.bin:", self.payload, None)
            for index in range(count)
        ), return_exceptions=True)

    async def test_batch_correlates_responses_and_retries_only_throttled_items(self):
        self.sub_status = {"1": 429, "2": 409}
        results = await self.run_files(3)
        self.assertEqual(results[0], ({"id": "0", "name": "file-0.bin", "size": len(self.payload)}, True))
        self.assertEqual(results[1][1], False)
        self.assertIsInstance(results[2], DriveError)
        self.assertEqual(results[2].status, 409)
        self.assertEqual(len(self.posts), 1)
        self.assertEqual(self.direct, [self.payload])
        self.assertEqual(self.delays, [9])

    async def test_batch_respects_the_payload_budget(self):
        self.payload *= 8
        results = await self.run_files(10)
        self.assertTrue(all(batched for item, batched in results))
        self.assertEqual([len(batch) for batch in self.posts], [4, 4, 2])
        self.assertFalse(self.direct)

    async def test_unsupported_batch_falls_back_to_individual_puts(self):
        self.envelope_status = 415
        results = await self.run_files(2) + await self.run_files(2)
        self.assertTrue(all(not batched for item, batched in results))
        self.assertEqual(len(self.posts), 1)
        self.assertEqual(len(self.direct), 4)

    async def test_ambiguous_envelope_is_not_replayed(self):
        self.envelope_status = 503
        results = await self.run_files(2)
        self.assertTrue(all(isinstance(result, CopyCommitUncertain) for result in results))
        self.assertEqual(len(self.posts), 1)
        self.assertFalse(self.direct)


class ConcurrencyTests(unittest.TestCase):
    def test_limit_probes_up_to_ten_and_reduces_when_the_rate_falls(self):
        window = CopyConcurrency()
        now = 0
        window.observe(now)
        for limit in range(3, 10):
            for _ in range(limit * 2):
                now += 1 / limit
                window.observe(now)
            self.assertEqual(window.limit, limit + 1)
        for _ in range(20):
            now += 1
            window.observe(now)
        self.assertEqual(window.limit, 9)
        window.throttled()
        self.assertEqual(window.limit, 4)

    def test_file_size_and_in_flight_bytes_constrain_the_adaptive_limit(self):
        copies = Copies(None, 1024 ** 3)
        copies.concurrency.limit = 10
        self.assertEqual(copies.parallel_for(64 * 1024), 10)
        self.assertEqual(copies.parallel_for(60 * 1024 ** 2), 3)
        self.assertEqual(copies.parallel_for(), 3)
        copies.stages = {index: SimpleNamespace(scheduled_size=10 * 1024 ** 2) for index in range(4)}
        self.assertEqual(copies.parallel_for(10 * 1024 ** 2), 4)
