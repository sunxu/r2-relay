"""Default Uvicorn startup emits redacted business logs without an override."""
import subprocess
import sys
import textwrap


def test_default_uvicorn_business_logging(tmp_path):
    # Isolated interpreter: no pytest logging configuration, and no real R2.
    script = textwrap.dedent("""
        import asyncio
        import hashlib
        import logging
        import sys
        from pathlib import Path

        import httpx
        import uvicorn
        from r2relay_vps.app import create_app
        from r2relay_vps.cache import CacheStore
        from r2relay_vps.config import load_download_settings

        uvicorn.Config("r2relay_vps.app:create_app", factory=True)
        logging.getLogger("httpx").setLevel(logging.INFO)
        logging.getLogger("httpcore").setLevel(logging.DEBUG)
        root = Path(sys.argv[1])
        app = create_app(CacheStore(root / "cache"), token="secret-test-token",
                         r2_transport=httpx.MockTransport(lambda r: httpx.Response(200)),
                         download_settings=load_download_settings(download_config_path=root / "absent.toml"),
                         download_root=root / "downloads")

        async def main():
            async with app.router.lifespan_context(app):
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="http://test"
                ) as client:
                    body = b"secret-test-body"
                    md5 = hashlib.md5(body).hexdigest()
                    headers = {"Authorization": "Bearer secret-test-token"}
                    p = (await client.post("/v1/parts/prepare", headers=headers, json={
                        "schema_version": 2, "request_id": "logging",
                        "md5": md5, "size": len(body),
                        "r2_request": {"method": "PUT", "url":
                            "https://acct.r2.cloudflarestorage.com/b/k?uploadId=secret-test-url&partNumber=1"},
                    })).json()
                    r = await client.put("/v1/parts/data/" + p["transfer_id"],
                        headers={**headers, "X-Content-MD5-Hex": md5}, content=body)
                    assert r.status_code == 200
                    for _ in range(100):
                        state = (await client.get("/v1/executions/" + p["execution_id"],
                                                    headers=headers)).json()
                        if state["status"] == "SUCCEEDED":
                            break
                        await asyncio.sleep(0.01)
                    assert state["status"] == "SUCCEEDED"
                assert logging.getLogger("httpx").getEffectiveLevel() >= logging.WARNING
                assert logging.getLogger("httpcore").getEffectiveLevel() >= logging.WARNING
                # A second lifespan configuration must not add duplicate handlers.
                from r2relay_vps.app import _configure_business_logging
                _configure_business_logging()
                logging.getLogger("r2relay.vps").info("idempotence-probe")
        asyncio.run(main())
    """)
    result = subprocess.run([sys.executable, "-c", script, str(tmp_path)],
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    output = result.stdout + result.stderr
    for marker in ("prepare MISS", "upload_data_timing", "staged md5=",
                   "R2 PUT start", "R2 PUT result", "idempotence-probe"):
        assert output.count(marker) == 1, output
    for secret in ("secret-test-token", "secret-test-body", "secret-test-url"):
        assert secret not in output
