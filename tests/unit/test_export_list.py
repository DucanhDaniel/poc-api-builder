"""Liệt kê file của job xuất trên S3: đọc hết mọi trang, không trả thiếu. Kho S3 giả lập.
  cd dapi && python -X utf8 -m unittest discover -s ../tests/unit -t ../tests/unit   (cần dapi/requirements.txt)"""
import asyncio
import sys
import unittest
from pathlib import Path
from unittest import mock
from xml.sax.saxutils import escape

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "dapi"))

from app import export as xp  # noqa: E402


class FakeS3:
    """ListObjectsV2 + DELETE. Token có ký tự đặc biệt (+ / = &) như token thật."""

    def __init__(self, n, broken=None):
        self.keys = [f"job/data_{i:05d}&.csv" for i in range(n)]
        self.broken, self.lists = broken, 0

    def __call__(self, req):
        if req.method == "DELETE":
            self.keys.remove(req.url.path.split("/", 2)[2])
            return httpx.Response(204)
        self.lists += 1
        p = req.url.params
        start = int(p["continuation-token"].split("&")[0].strip("+/=")) if "continuation-token" in p else 0
        end = start + int(p["max-keys"])
        more = end < len(self.keys)
        nxt = f"+/{end}=&x" if self.broken != "same" else "+/0=&x"
        body = "".join(f"<Contents><Key>{escape(k)}</Key><Size>{7}</Size></Contents>" for k in self.keys[start:end])
        body += f"<IsTruncated>{str(more).lower()}</IsTruncated>"
        if more and self.broken != "missing":
            body += f"<NextContinuationToken>{escape(nxt)}</NextContinuationToken>"
        return httpx.Response(200, text=f"<ListBucketResult>{body}</ListBucketResult>")


def go(s3, fn):
    async def main():
        async with httpx.AsyncClient(transport=httpx.MockTransport(s3)) as c:
            with mock.patch.object(xp, "http", lambda: c), mock.patch.object(xp, "S3_ACCESS_KEY", "k"):
                return await fn("job/")
    return asyncio.run(main())


class ListObjects(unittest.TestCase):
    def test_all_pages(self):
        for n, pages in ((0, 1), (1, 1), (1000, 1), (1001, 2), (2500, 3)):
            s3 = FakeS3(n)
            files = go(s3, xp.list_objects)
            self.assertEqual([f["key"] for f in files], s3.keys, n)
            self.assertEqual((sum(f["size"] for f in files), s3.lists), (7 * n, pages))

    def test_truncated_without_token_fails(self):
        for broken in ("missing", "same"):
            with self.assertRaisesRegex(RuntimeError, "truncated"):
                go(FakeS3(2500, broken), xp.list_objects)

    def test_delete_removes_every_file(self):
        s3 = FakeS3(1500)
        self.assertEqual(go(s3, xp.delete_objects), 1500)
        self.assertEqual(s3.keys, [])


if __name__ == "__main__":
    unittest.main()
