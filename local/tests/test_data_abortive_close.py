"""Real HTTPS sockets: timeout/cancellation resets only the DATA connection."""
import asyncio
import socket
import ssl
import subprocess
import threading
import time

import httpx
import pytest

from r2relay_local.relay import RelayClient, RelayOutcomeUnknown


@pytest.fixture(scope="module")
def tls_files(tmp_path_factory):
    root = tmp_path_factory.mktemp("data-reset-tls")
    cert, key = root / "cert.pem", root / "key.pem"
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
         "-keyout", str(key), "-out", str(cert), "-days", "1",
         "-subj", "/CN=localhost", "-addext", "subjectAltName=IP:127.0.0.1"],
        check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    return cert, key


@pytest.mark.parametrize("mode", ["read_timeout", "write_timeout", "cancel", "success", "http_error"])
async def test_data_socket_close(mode, tls_files, monkeypatch, caplog):
    cert, key = tls_files
    monkeypatch.setenv("R2_RELAY_HTTP2", "0")
    monkeypatch.setenv("R2_RELAY_VPS_CA_FILE", str(cert))
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    got_headers = threading.Event()
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    listener.settimeout(5)

    def peer():
        raw, _ = listener.accept()
        with raw:
            raw.settimeout(5)
            with context.wrap_socket(raw, server_side=True, suppress_ragged_eofs=False) as conn:
                if mode == "write_timeout":
                    # Leave the sender's TCP/transport queue full until its write times out.
                    time.sleep(1)
                try:
                    incoming = b""
                    while b"\r\n\r\n" not in incoming:
                        chunk = conn.recv(65536)
                        if not chunk:
                            return "EOF"
                        incoming += chunk
                    header, data = incoming.split(b"\r\n\r\n", 1)
                    assert b"connection: close" in header.lower()
                    got_headers.set()
                    if mode in ("success", "http_error"):
                        size = int(next(line.split(b":", 1)[1] for line in header.split(b"\r\n")
                                        if line.lower().startswith(b"content-length:")))
                        while len(data) < size:
                            chunk = conn.recv(65536)
                            assert chunk
                            data += chunk
                        status = b"200 OK" if mode == "success" else b"408 Request Timeout"
                        conn.sendall(b"HTTP/1.1 " + status +
                                     b"\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                    while conn.recv(65536):
                        pass
                    return "EOF"
                except ConnectionResetError:
                    return "RST"
                except ssl.SSLEOFError:
                    return "EOF"

    peer_task = asyncio.create_task(asyncio.to_thread(peer))
    relay = RelayClient(f"https://127.0.0.1:{listener.getsockname()[1]}", "private-token",
                        request_timeout=0.3 if mode in ("read_timeout", "write_timeout") else 3)
    try:
        body = b"x" * (32 * 1024 * 1024 if mode == "write_timeout" else 1024)
        with caplog.at_level("INFO", logger="r2relay.local.timing"):
            request = relay._request("PUT", "/v1/parts/data/test", content=body)
            if mode == "cancel":
                task = asyncio.create_task(request)
                assert await asyncio.to_thread(got_headers.wait, 2)
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            elif mode == "success":
                assert (await request).status_code == 200
            else:
                with pytest.raises(RelayOutcomeUnknown) as caught:
                    await request
                if mode == "read_timeout":
                    assert isinstance(caught.value.__cause__, httpx.ReadTimeout)
                elif mode == "write_timeout":
                    assert isinstance(caught.value.__cause__, httpx.WriteTimeout)
                else:
                    assert caught.value.http_status == 408

            # Observe the peer before closing the shared clients. A graceful EOF
            # is not sufficient evidence for the timeout/cancel cases.
            outcome = await asyncio.wait_for(peer_task, 6)
            if mode in ("success", "http_error"):
                assert outcome == "EOF"
                assert "upload_data_abortive_close" not in caplog.text
            else:
                assert outcome == "RST"
                assert "upload_data_abortive_close outcome=requested" in caplog.text
            assert "private-token" not in caplog.text
            assert not relay.client.is_closed
            assert not relay._data_client.is_closed
    finally:
        await relay.close()
        listener.close()
        await asyncio.gather(peer_task, return_exceptions=True)
