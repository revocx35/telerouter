"""Standalone stdio to streamable HTTP adapter on the SSH host. One server per process."""
import http.client
import json
import ssl
import sys
from pathlib import Path
from urllib.parse import urlsplit


def exchange(server, headers, message):
    url = urlsplit(server["url"])
    if url.scheme == "https":
        context = ssl.create_default_context(cadata=server.get("tls_ca") or None)
        conn = http.client.HTTPSConnection(url.hostname, url.port, timeout=120, context=context)
    else:
        conn = http.client.HTTPConnection(url.hostname, url.port, timeout=120)
    try:
        conn.request("POST", url.path or "/", json.dumps(message), headers)
        response = conn.getresponse()
        if response.status not in (200, 202, 204):
            raise ValueError("MCP request failed")
        if "id" not in message:
            return
        if response.getheader("Content-Type", "").startswith("text/event-stream"):
            data = []
            size = 0
            for line in iter(lambda: response.readline((16 << 20) + 1), b""):
                size += len(line)
                if size > 16 << 20:
                    raise ValueError("MCP event too large")
                if line.startswith(b"data:"):
                    data.append(line[5:])
                elif not line.strip() and data:
                    item = json.loads(b"".join(data))
                    data.clear()
                    if item.get("id") == message["id"]:
                        break
            else:
                raise ValueError("missing MCP response")
        else:
            item = json.loads(response.read(16 << 20))
        if message.get("method") == "initialize" and "result" in item:
            if response.getheader("Mcp-Session-Id"):
                headers["Mcp-Session-Id"] = response.getheader("Mcp-Session-Id")
            headers["MCP-Protocol-Version"] = item["result"]["protocolVersion"]
        return item
    finally:
        conn.close()


def request_headers(server):
    headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
    if server["token"]:
        headers["Authorization"] = "Bearer " + server["token"]
    return headers


def main():
    servers = json.loads(Path(__file__).with_name("servers.json").read_text())
    if sys.argv[1] == "--check":
        for server in servers.values():
            result = exchange(server, request_headers(server), {
                "jsonrpc": "2.0", "id": 1, "method": "initialize",
                "params": {"protocolVersion": "2025-03-26", "capabilities": {},
                           "clientInfo": {"name": "telerouter", "version": "1"}}})
            if "result" not in result:
                return
        print("ok")
        return
    server = servers[sys.argv[1]]
    headers = request_headers(server)
    for line in sys.stdin:
        message = json.loads(line)
        try:
            result = exchange(server, headers, message)
        except Exception:
            result = {"jsonrpc": "2.0", "id": message.get("id"),
                      "error": {"code": -32603, "message": "MCP request failed. Check TLS and access."}}
        if "id" in message:
            payload = json.dumps(result)
            # Keep short credentials from corrupting protocol fields such as numeric IDs.
            token = server["token"]
            if token:
                payload = payload.replace("Bearer " + token, "Bearer [redacted]")
                if len(token) >= 8:
                    payload = payload.replace(token, "[redacted]")
            print(payload, flush=True)


if __name__ == "__main__":
    try:
        main()
    except Exception:
        sys.exit(1)
